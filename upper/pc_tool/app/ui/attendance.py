"""Class/dorm group management, explicit sessions and CSV export."""
from datetime import date
import tkinter as tk
from tkinter import ttk,messagebox
from .base import Page
from app.services.attendance import KINDS,STATUSES,date_bounds

class AttendancePage(Page):
    title='分组与考勤'
    def __init__(self,master,app):
        super().__init__(master,app)
        self.service=getattr(app,'attendance',None);self._groups={};self._sessions={};self._roster={};self._loading=False;self._refresh_requested=False
        self._selected_group=None;self._selected_session=None;self._seen_revision=-1;self._editor=None;self._shown=False
        self._importer=None
        self.columnconfigure(0,weight=1);self.rowconfigure(1,weight=1)
        toolbar=ttk.Frame(self);toolbar.grid(row=0,column=0,sticky='ew',pady=(0,8))
        self.buttons=[]
        for col,(label,action) in enumerate([('新增分组',lambda:self.edit_group(True)),('编辑分组/成员',self.edit_group),
            ('停用分组',self.archive_group),('刷新',self.refresh)]):
            button=ttk.Button(toolbar,text=label,command=action);button.grid(row=0,column=col,padx=3);self.buttons.append(button)
        demo=bool(self.service and getattr(self.service.repository,'mode','formal')=='demo')
        self.demo_mode=tk.BooleanVar(value=demo)
        self.mode_button=ttk.Checkbutton(toolbar,text='演示模式',variable=self.demo_mode,command=self.switch_mode)
        self.mode_button.grid(row=0,column=4,padx=8)
        if not callable(getattr(app,'request_attendance_mode',None)):self.mode_button.configure(state='disabled')
        self.import_button=ttk.Button(toolbar,text='导入演示人员',command=self.import_demo_people,state='normal' if demo else 'disabled')
        self.import_button.grid(row=0,column=5,padx=3)
        ttk.Label(toolbar,text='独立演示考勤库' if demo else '正式考勤库').grid(row=0,column=6,padx=6)
        panel=ttk.Panedwindow(self,orient='horizontal');panel.grid(row=1,column=0,sticky='nsew')
        left=ttk.LabelFrame(panel,text='班级 / 寝室 / 其他分组',padding=6);right=ttk.Frame(panel)
        panel.add(left,weight=1);panel.add(right,weight=3)
        left.rowconfigure(0,weight=1);left.columnconfigure(0,weight=1)
        self.groups=self._tree(left,('名称','类型','位置/寝室号','成员'),(115,55,105,45),height=13)
        self.groups.grid(row=0,column=0,sticky='nsew');self._scroll(left,self.groups,0,1)
        self.groups.bind('<<TreeviewSelect>>',self._group_selected)
        self.groups.bind('<Double-Button-1>',lambda event:self.edit_group())
        right.columnconfigure(0,weight=1);right.rowconfigure(2,weight=1);right.rowconfigure(3,weight=1)
        self.group_label=ttk.Label(right,text='请选择分组',wraplength=720);self.group_label.grid(row=0,column=0,sticky='w')
        controls=ttk.Frame(right);controls.grid(row=1,column=0,sticky='ew',pady=6)
        ttk.Label(controls,text='场次名').grid(row=0,column=0)
        self.title_var=tk.StringVar();ttk.Entry(controls,textvariable=self.title_var,width=21).grid(row=0,column=1,padx=4)
        ttk.Label(controls,text='迟到(分；0不区分)').grid(row=0,column=2)
        self.late=tk.StringVar(value='0');ttk.Entry(controls,textvariable=self.late,width=4).grid(row=0,column=3,padx=4)
        self.start_button=ttk.Button(controls,text='开始本组考勤',command=self.start_session);self.start_button.grid(row=1,column=0,columnspan=2,sticky='ew',pady=5)
        self.end_button=ttk.Button(controls,text='结束所选场次',command=self.end_session);self.end_button.grid(row=1,column=2,columnspan=2,sticky='ew',padx=4)
        sessions=ttk.LabelFrame(right,text='考勤场次（所选日期内最近200场）',padding=5);sessions.grid(row=2,column=0,sticky='nsew')
        sessions.columnconfigure(0,weight=1);sessions.rowconfigure(0,weight=1)
        self.sessions=self._tree(sessions,('场次','开始时间','状态','应到','已到','待确认','缺勤'),(140,150,70,45,45,55,45),height=3)
        self.sessions.grid(row=0,column=0,sticky='nsew');self._scroll(sessions,self.sessions,0,1)
        self.sessions.bind('<<TreeviewSelect>>',self._session_selected)
        roster=ttk.LabelFrame(right,text='本场成员与签到结果',padding=5);roster.grid(row=3,column=0,sticky='nsew',pady=(6,0))
        roster.columnconfigure(0,weight=1);roster.rowconfigure(0,weight=1)
        self.roster=self._tree(roster,('编号','姓名','结果','首次签到时间','相似度'),(115,100,130,170,65),height=4)
        self.roster.grid(row=0,column=0,sticky='nsew');self._scroll(roster,self.roster,0,1)
        self.roster.bind('<<TreeviewSelect>>',lambda event:self._review_buttons())
        self.roster.bind('<Double-Button-1>',lambda event:self.open_person_detail())
        review=ttk.Frame(roster);review.grid(row=1,column=0,sticky='ew',pady=(5,0))
        self.confirm_button=ttk.Button(review,text='确认所选人员缺勤',command=lambda:self.review_absence(True),state='disabled')
        self.confirm_button.pack(side='left',padx=3)
        self.revoke_button=ttk.Button(review,text='撤销缺勤确认',command=lambda:self.review_absence(False),state='disabled')
        self.revoke_button.pack(side='left',padx=3)
        ttk.Button(review,text='查看所选人员资料',command=self.open_person_detail).pack(side='left',padx=3)
        filters=ttk.Frame(self);filters.grid(row=2,column=0,sticky='ew',pady=8)
        self.first=tk.StringVar(value=date.today().isoformat());self.last=tk.StringVar(value=date.today().isoformat())
        ttk.Label(filters,text='日期').grid(row=0,column=0)
        ttk.Entry(filters,textvariable=self.first,width=11).grid(row=0,column=1,padx=4)
        ttk.Label(filters,text='至').grid(row=0,column=2);ttk.Entry(filters,textvariable=self.last,width=11).grid(row=0,column=3,padx=4)
        for col,(label,action) in enumerate([('查询',self.refresh),('导出本组日期范围',self.export_range),('导出所选场次',self.export_session)],4):
            button=ttk.Button(filters,text=label,command=action);button.grid(row=0,column=col,padx=3);self.buttons.append(button)
        bar=ttk.Frame(self);bar.grid(row=3,column=0,sticky='ew');bar.columnconfigure(0,weight=1)
        self.export_path=tk.StringVar();ttk.Entry(bar,textvariable=self.export_path,state='readonly').grid(row=0,column=0,sticky='ew')
        ttk.Button(bar,text='复制导出路径',command=self.copy_export_path).grid(row=0,column=1,padx=4)
        self.status=ttk.Label(self,text='识别只在已开始的考勤场次内签到；同场次同一成员只记录一次。',wraplength=1080)
        self.status.grid(row=4,column=0,sticky='w',pady=(5,0))
        ttk.Label(self,text='成员名单与姓名在场次开始时固定。结束后未签到仍待确认，只有人工确认才计为缺勤；中断场次不直接判缺勤。\n'
                  '可在语音页询问“今天某班考勤情况”或“导出某寝室今天的考勤”。',wraplength=1080).grid(row=5,column=0,sticky='w',pady=(4,0))
        if self.service is None:
            for button in self.buttons+[self.start_button,self.end_button]:button.configure(state='disabled')
            self.status.configure(text='考勤服务尚未启动')

    @staticmethod
    def _tree(parent,columns,widths,height):
        tree=ttk.Treeview(parent,columns=columns,show='headings',selectmode='browse',height=height)
        for name,width in zip(columns,widths):tree.heading(name,text=name);tree.column(name,width=width,minwidth=40,stretch=True)
        return tree
    @staticmethod
    def _scroll(parent,tree,row,col):
        scroll=ttk.Scrollbar(parent,command=tree.yview);scroll.grid(row=row,column=col,sticky='ns');tree.configure(yscrollcommand=scroll.set)
    @property
    def repo(self):return self.service.repository
    def _changing_mode(self):
        if getattr(self.app,'_attendance_mode_pending',False):
            self.status.configure(text='考勤模式正在切换，请等待软件重新打开');return True
        return False
    def switch_mode(self):
        current=bool(self.service and getattr(self.repo,'mode','formal')=='demo')
        requested=bool(self.demo_mode.get())
        if requested==current:return
        if self.service is None or self._changing_mode():self.demo_mode.set(current);return
        if self.service.snapshot().get('active'):
            self.demo_mode.set(current);self.status.configure(text='请先结束正在进行的考勤，再切换模式');return
        handler=getattr(self.app,'request_attendance_mode',None)
        if not callable(handler):self.demo_mode.set(current);return
        try:
            accepted=handler(requested)
            if accepted is False:self.demo_mode.set(current)
            else:self.status.configure(text='正在保存模式并安全重启软件，正式与演示考勤数据分别保留')
        except Exception as exc:
            self.demo_mode.set(current);self.status.configure(text='切换失败：'+str(exc))
    def import_demo_people(self):
        if self.service is None or self._changing_mode():return
        if getattr(self.repo,'mode','formal')!='demo':self.status.configure(text='请先进入演示模式');return
        if self._importer is not None and self._importer.winfo_exists():self._importer.lift();return
        win=tk.Toplevel(self);self._importer=win;win.title('选择参加演示的登记人员');win.geometry('620x440');win.transient(self.winfo_toplevel())
        frame=ttk.Frame(win,padding=12);frame.pack(fill='both',expand=True);frame.columnconfigure(0,weight=1);frame.rowconfigure(1,weight=1)
        ttk.Label(frame,text='请选择已同意参加演示的人员。只复制编号和姓名，不复制人脸特征、照片或历史记录。',wraplength=580).grid(row=0,column=0,sticky='w',pady=(0,8))
        people=self._tree(frame,('编号','姓名'),(260,230),height=10);people.configure(selectmode='extended');people.grid(row=1,column=0,sticky='nsew')
        self._scroll(frame,people,1,1)
        for owner in self.app.data.owner_records():people.insert('','end',iid=str(owner['owner_id']),values=(owner['owner_id'],owner['name']))
        note=ttk.Label(frame,text='按Ctrl/Shift选择人员；不选择不会导入任何人。');note.grid(row=2,column=0,sticky='w',pady=8)
        def save():
            selected=list(people.selection())
            if not selected:note.configure(text='请先选择已同意参加演示的人员');return
            from app.services.demo_attendance import import_demo_owners
            source=getattr(self.repo,'source_database',self.app.data.store.path)
            def update():
                result=import_demo_owners(self.repo,source,selected)
                self.app.post(lambda:win.destroy() if win.winfo_exists() else None,critical=True)
                return result
            self._action(update,'所选人员编号与姓名已导入演示库，请设置演示分组和成员')
        ttk.Button(frame,text='导入所选人员',command=save).grid(row=3,column=0,sticky='e')
    def on_show(self):
        self._shown=True;self.refresh();self.start_tick(750,self.tick)
    def on_hide(self):self._shown=False;super().on_hide()
    def tick(self):
        if self.service:
            info=self.service.snapshot()
            if info['error']:self.status.configure(text=info['error'])
            if info['revision']!=self._seen_revision:self.refresh()
    @staticmethod
    def _fill(tree,rows):
        wanted={str(key):tuple(values) for key,values in rows}
        for key in tree.get_children():
            if key not in wanted:tree.delete(key)
        for index,(key,values) in enumerate(wanted.items()):
            if tree.exists(key):tree.item(key,values=values);tree.move(key,'',index)
            else:tree.insert('','end',iid=key,values=values)
    def refresh(self):
        if self.service is None:return
        if self._loading:self._refresh_requested=True;return
        try:first,last=date_bounds(self.first.get().strip(),self.last.get().strip())
        except ValueError as exc:self.status.configure(text=str(exc));return
        self._loading=True;group=self._selected_group;session=self._selected_session;revision=self.service.snapshot()['revision']
        def run():
            try:
                result=(self.repo.groups(),self.repo.sessions(group,first,last),self.repo.rows(session_id=session) if session else [])
                self.app.post(lambda:self._loaded(result,group,session,revision,(first,last)),critical=True)
            except Exception as exc:self.app.post(lambda error=str(exc):self._failed_refresh(error),critical=True)
        if not self.app.run_background('attendance-ui-refresh',run):
            self._loading=False;self.after(20,self.refresh)
    def _failed_refresh(self,error):
        self._loading=False
        if self.winfo_exists():self.status.configure(text='读取考勤失败：'+error)
        if self._refresh_requested:self._refresh_requested=False;self.after_idle(self.refresh)
    def _loaded(self,result,group,session,revision,dates):
        self._loading=False
        if not self.winfo_exists():return
        retry=self._refresh_requested;self._refresh_requested=False
        if (group,session,dates)!=(self._selected_group,self._selected_session,(self.first.get().strip(),self.last.get().strip())):
            self.after_idle(self.refresh);return
        groups,sessions,roster=result;self._groups={g['id']:g for g in groups};self._sessions={s['id']:s for s in sessions};self._roster={r['owner_id']:r for r in roster}
        self._fill(self.groups,[(g['id'],(g['name'],g['kind'],g['location'],g['members'])) for g in groups])
        self._fill(self.sessions,[(s['id'],(s['title'],s['started_at'][:19].replace('T',' '),STATUSES[s['status']],s['total'],s['present'],s.get('pending',0),s.get('confirmed_absent',0))) for s in sessions])
        self._fill(self.roster,[(r['owner_id'],(r['owner_id'],r['name'],r['attendance_status'],
            (r['seen_at'] or '').replace('T',' '),('%.2f'%r['score']) if r['score'] is not None else '')) for r in roster])
        info=self.service.snapshot();self._seen_revision=revision
        group_info=self._groups.get(group)
        self.group_label.configure(text=('%s · %s · %s｜%d位成员'%(group_info['kind'],group_info['name'],group_info['location'] or '未填位置',group_info['members'])) if group_info else '请选择分组')
        self.start_button.configure(state='normal' if group_info and not info['active'] and info.get('ready',True) else 'disabled')
        self.end_button.configure(state='normal' if self._sessions.get(session,{}).get('status')=='open' else 'disabled')
        self._review_buttons()
        if info['active']:self.status.configure(text='正在考勤：'+info['active']['group_name']+' / '+info['active']['title'])
        if group is None and groups:self.groups.selection_set(groups[0]['id'])
        elif group and session is None and sessions:
            chosen=next((s for s in sessions if s['status']=='open'),sessions[0]);self.sessions.selection_set(chosen['id'])
        if retry:self.after_idle(self.refresh)
    def _group_selected(self,event=None):
        selected=self.groups.selection();value=selected[0] if selected else None
        if value!=self._selected_group:
            self._selected_group=value;self._selected_session=None;self.refresh()
    def _session_selected(self,event=None):
        selected=self.sessions.selection();value=selected[0] if selected else None
        if value!=self._selected_session:self._selected_session=value;self.refresh()
    def _action(self,action,message):
        if self.service is None or self._changing_mode():return
        self.status.configure(text='正在处理…')
        def run():
            try:
                if getattr(self.app,'_attendance_mode_pending',False):raise ValueError('考勤模式正在切换，本次写入已取消')
                result=action();self.service.refresh();self.app.post(lambda:self._action_done(message,result),critical=True)
            except Exception as exc:self.app.post(lambda error=str(exc):self.status.configure(text='操作失败：'+error),critical=True)
        if not self.app.run_background('attendance-ui-action',run):self.status.configure(text='上一项考勤操作仍在处理，请稍候')
    def _action_done(self,message,result):
        if not self.winfo_exists():return
        self.status.configure(text=message)
        if isinstance(result,dict) and result.get('path'):self.export_path.set(result['path'])
        self.refresh()
    def start_session(self):
        if self._changing_mode():return
        if self.service and not self.service.snapshot().get('ready',True):
            self.status.configure(text='考勤数据库正在恢复，请稍候再开始');return
        group=self._selected_group
        if not group:self.status.configure(text='请先选择分组');return
        try:late=int(self.late.get())
        except ValueError:self.status.configure(text='迟到阈值应为整数分钟');return
        title=self.title_var.get().strip()
        self._action(lambda:self.repo.start_session(group,title,late),'考勤已开始；已确认身份的本组成员将自动签到')
    def end_session(self):
        session=self._selected_session
        if not session:self.status.configure(text='请先选择进行中的场次');return
        if not messagebox.askyesno('结束考勤','结束后未签到成员仍为待确认，不会自动计为缺勤。确认结束？',parent=self):return
        self._action(lambda:self.repo.end_session(session),'考勤已结束')
    def _selected_roster_row(self):
        selected=self.roster.selection()
        row=self._roster.get(selected[0]) if selected else None
        return row if row and row['session_id']==self._selected_session else None
    def _review_buttons(self):
        row=self._selected_roster_row()
        reviewable=bool(row and row['status']=='closed' and not row['seen_at'] and not getattr(self.app,'_attendance_mode_pending',False))
        confirmed=bool(row and row.get('absence_confirmed'))
        self.confirm_button.configure(state='normal' if reviewable and not confirmed else 'disabled')
        self.revoke_button.configure(state='normal' if reviewable and confirmed else 'disabled')
    def review_absence(self,confirmed):
        if self._changing_mode():return
        row=self._selected_roster_row()
        if not row:self.status.configure(text='请先选择本场的一位成员');return
        if row['status']!='closed' or row['seen_at']:
            self.status.configure(text='只有已正常结束且未签到的成员，才能人工确认缺勤');return
        action='确认缺勤' if confirmed else '撤销缺勤确认'
        if not messagebox.askyesno(action,('确认已核实%s在本场缺勤？' if confirmed else '撤销%s的缺勤确认，恢复为待确认？')%row['name'],parent=self):return
        method=self.repo.confirm_absence if confirmed else self.repo.revoke_absence
        self._action(lambda:method(row['session_id'],row['owner_id'],'界面人工确认' if confirmed else '界面撤销确认'),action+'已保存')
    def open_person_detail(self):
        row=self._selected_roster_row()
        if not row:self.status.configure(text='请先选择本场的一位成员');return
        from .details import show_face_details
        show_face_details(self.app,'owner',row['owner_id'])
    def archive_group(self):
        group=self._selected_group
        if not group:self.status.configure(text='请先选择分组');return
        if not messagebox.askyesno('停用分组','停用后不再开始新的考勤，已有历史记录仍保留。继续？',parent=self):return
        self._action(lambda:self.repo.archive_group(group),'分组已停用，历史考勤仍可通过AI按分组查询/导出')
    def export_range(self):
        group=self._selected_group
        if not group:self.status.configure(text='请先选择要导出的分组');return
        try:first,last=date_bounds(self.first.get().strip(),self.last.get().strip())
        except ValueError as exc:self.status.configure(text=str(exc));return
        self._action(lambda:self.repo.export(group,first,last),'CSV已生成，可复制下方路径获取文件')
    def export_session(self):
        session=self._selected_session
        if not session:self.status.configure(text='请先选择考勤场次');return
        self._action(lambda:self.repo.export(session_id=session),'本场次CSV已生成，可复制下方路径获取文件')
    def copy_export_path(self):
        path=self.export_path.get()
        if not path:self.status.configure(text='请先导出考勤记录');return
        self.clipboard_clear();self.clipboard_append(path);self.status.configure(text='导出文件路径已复制')
    def edit_group(self,new=False):
        if self.service is None or self._changing_mode():return
        if self._editor is not None and self._editor.winfo_exists():self._editor.lift();return
        group=None if new else self._groups.get(self._selected_group)
        if not new and not group:self.status.configure(text='请先选择要编辑的分组');return
        win=tk.Toplevel(self);self._editor=win;win.title('分组与成员设置');win.geometry('720x610');win.transient(self.winfo_toplevel())
        frame=ttk.Frame(win,padding=12);frame.pack(fill='both',expand=True);frame.columnconfigure(1,weight=1);frame.rowconfigure(4,weight=1)
        name=tk.StringVar(value=group['name'] if group else '');kind=tk.StringVar(value=group['kind'] if group else '班级');location=tk.StringVar(value=group['location'] if group else '')
        for row,(label,var) in enumerate([('名称（如自动化1班、301寝室）',name),('类型',kind),('位置/楼栋与寝室号',location)]):
            ttk.Label(frame,text=label).grid(row=row,column=0,sticky='w',pady=5)
            widget=ttk.Combobox(frame,textvariable=var,values=KINDS,state='readonly') if row==1 else ttk.Entry(frame,textvariable=var)
            widget.grid(row=row,column=1,sticky='ew',padx=8)
        ttk.Label(frame,text='按Ctrl/Shift多选成员；本次修改仅影响下次开始的考勤。',wraplength=650).grid(row=3,column=0,columnspan=2,sticky='w',pady=8)
        members=self._tree(frame,('编号','姓名'),(200,300),height=10);members.configure(selectmode='extended')
        members.grid(row=4,column=0,columnspan=2,sticky='nsew')
        note=ttk.Label(frame,text='正在读取当前考勤库的人员目录…');note.grid(row=5,column=0,columnspan=2,sticky='w',pady=8)
        bar=ttk.Frame(frame);bar.grid(row=6,column=0,columnspan=2,sticky='e')
        def save():
            values=(name.get(),kind.get(),location.get(),list(members.selection()))
            def update():
                result=self.repo.save_group(values[0],values[1],values[2],group['id'] if group else None,members=values[3])
                self.app.post(lambda:win.destroy() if win.winfo_exists() else None,critical=True);return result
            self._action(update,'分组及成员已保存')
        save_button=ttk.Button(bar,text='保存分组与成员',command=save,state='disabled');save_button.pack(side='left',padx=4)
        ttk.Button(bar,text='取消',command=win.destroy).pack(side='left',padx=4)
        def loaded(people,ids):
            if not win.winfo_exists():return
            for owner in people:members.insert('','end',iid=str(owner['owner_id']),values=(owner['owner_id'],owner['name']))
            members.selection_set([value for value in ids if members.exists(value)]);save_button.configure(state='normal')
            note.configure(text='已加载当前库人员；可多选后保存' if people else '当前库暂无人员；请先登记，演示模式请先导入演示人员')
        def run():
            try:
                people=self.repo.people();ids=self.repo.members(group['id']) if group else set()
                self.app.post(lambda:loaded(people,ids),critical=True)
            except Exception as exc:
                def failed(error=str(exc)):
                    if win.winfo_exists():note.configure(text='成员读取失败，请关闭后重试：'+error)
                self.app.post(failed,critical=True)
        def load_members():
            if not win.winfo_exists():return
            if not self.app.run_background('attendance-group-load',run):win.after(50,load_members)
        load_members()
