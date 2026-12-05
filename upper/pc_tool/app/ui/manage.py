"""面部数据管理：住户列表 + 识别历史（每行后半段是采集时间/快照）。

识别历史读的是 events 表：登记住户会写一条 kind=system 的记录，
认出住户/陌生人也各写一条，所以这里能看到"什么时候、谁、相似度多少、采集照在哪"。
"""
from __future__ import annotations

import threading
from tkinter import messagebox, simpledialog, ttk

from .base import Page
from app.ui.enroll import normalize_gender

KIND_TEXT = {
    "owner": "认出住户",
    "stranger": "陌生人",
    "unrecognized": "未识别",
    "system": "系统/登记",
    "weapon": "武器告警",
    "weapon_review": "武器待复查",
}


class ManagePage(Page):
    title = "面部管理"

    def __init__(self, master, app) -> None:
        super().__init__(master, app)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="刷新", command=self.reload).grid(row=0, column=0, padx=4)
        ttk.Button(bar, text="改资料", command=self.edit_selected).grid(row=0, column=1, padx=4)
        ttk.Button(bar, text="删除", command=self.delete_selected).grid(row=0, column=2, padx=4)
        ttk.Button(bar, text="查看采集照", command=self.open_photo).grid(row=0, column=3, padx=4)
        ttk.Button(bar, text="查看资料", command=self.show_detail).grid(row=0,column=4,padx=4)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.grid(row=0, column=5, padx=12)

        panes = ttk.PanedWindow(self, orient="vertical")
        panes.grid(row=1, column=0, sticky="nsew", pady=(8, 0))

        # ---------- 住户列表 ----------
        owners_frame = ttk.LabelFrame(panes, text="已登记住户", padding=6)
        owners_frame.rowconfigure(0, weight=1)
        owners_frame.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            owners_frame, columns=("id", "name", "gender", "phone", "created", "descriptor"), show="headings"
        )
        for column, text, width in (
            ("id", "编号", 140),
            ("name", "姓名", 120),
            ("gender", "性别", 60),
            ("phone", "电话", 120),
            ("created", "登记时间", 160),
            ("descriptor", "特征版本", 120),
        ):
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        owner_scroll = ttk.Scrollbar(owners_frame, orient="vertical", command=self.tree.yview)
        owner_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=owner_scroll.set)
        self.tree.bind("<Double-1>", lambda event: self._double_open(self.tree,event,self.show_detail))
        self.tree.bind('<Return>',lambda event:self.show_detail())
        panes.add(owners_frame, weight=2)

        # ---------- 识别历史 ----------
        history_frame = ttk.LabelFrame(panes, text="识别历史（后半段是采集时间与采集照）", padding=6)
        history_frame.rowconfigure(0, weight=1)
        history_frame.columnconfigure(0, weight=1)
        self.history = ttk.Treeview(
            history_frame,
            columns=("kind", "object", "score", "event_time", "snap"),
            show="headings",
            height=10,
        )
        # 注意顺序：时间/快照放在后半段，一行扫过去先看"谁、多像"，再看"什么时候采的"
        for column, text, width in (
            ("kind", "类型", 90),
            ("object", "对象", 130),
            ("score", "相似度", 70),
            ("event_time", "采集时间", 170),
            ("snap", "采集照", 320),
        ):
            self.history.heading(column, text=text)
            self.history.column(column, width=width, anchor="w")
        self.history.grid(row=0, column=0, sticky="nsew")
        history_scroll = ttk.Scrollbar(history_frame, orient="vertical", command=self.history.yview)
        history_scroll.grid(row=0, column=1, sticky="ns")
        self.history.configure(yscrollcommand=history_scroll.set)
        self.history.bind("<Double-1>", lambda event:self._double_open(self.history,event,self.open_history_snap))
        self.history.bind('<Return>',lambda event:self.open_history_snap())
        ttk.Button(history_frame,text='查看所选记录详情',command=self.open_history_snap).grid(row=1,column=0,sticky='w',pady=(4,0))
        panes.add(history_frame, weight=3)

        # ---------- 陌生人（按人聚合） ----------
        # 改造前这里只有 events 里散落的 kind='unrecognized'，看不出"同一个人来过几次"。
        strangers_frame = ttk.LabelFrame(panes, text="陌生人档案（按人聚合，同一人只占一行）", padding=6)
        strangers_frame.rowconfigure(0, weight=1)
        strangers_frame.columnconfigure(0, weight=1)
        self.strangers = ttk.Treeview(
            strangers_frame,
            columns=("sid", "hits", "events", "first", "last", "desc", "snap"),
            show="headings",
            height=6,
        )
        for column, text, width in (
            ("sid", "陌生人编号", 150),
            ("hits", "出现次数", 70),
            ("events", "关联事件", 70),
            ("first", "首次", 150),
            ("last", "最近", 150),
            ("desc", "备注", 120),
            ("snap", "最近采集照", 260),
        ):
            self.strangers.heading(column, text=text)
            self.strangers.column(column, width=width, anchor="w")
        self.strangers.grid(row=0, column=0, sticky="nsew")
        stranger_scroll = ttk.Scrollbar(strangers_frame, orient="vertical", command=self.strangers.yview)
        stranger_scroll.grid(row=0, column=1, sticky="ns")
        self.strangers.configure(yscrollcommand=stranger_scroll.set)
        self.strangers.bind("<Double-1>", lambda event:self._double_open(self.strangers,event,self.open_stranger_snap))
        self.strangers.bind('<Return>',lambda event:self.open_stranger_snap())
        ttk.Button(strangers_frame,text='查看所选陌生人资料',command=self.open_stranger_snap).grid(row=1,column=0,sticky='w',pady=(4,0))
        panes.add(strangers_frame, weight=2)

        self._snap_paths = {}
        self._stranger_snaps = {}
        self._history_records={};self._stranger_records={};self._cache_revision_seen=-1
        self.status_label=ttk.Label(self,text='双击列表或选择后点击查看，可在软件内查看资料和照片。',wraplength=1000)
        self.status_label.grid(row=2,column=0,sticky='w',pady=(6,0))

    # ---------- 生命周期 ----------
    def on_show(self) -> None:
        self.reload()
        self.start_tick(250,self._refresh_if_changed)

    def reload(self) -> None:
        self.app.data.refresh()
        self._render_cache()

    def _refresh_if_changed(self):
        revision=getattr(self.app.data,'cache_revision',None)
        if revision is not None and revision!=self._cache_revision_seen:self._render_cache()

    def _render_cache(self):
        selected=[tuple(tree.selection()) for tree in (self.tree,self.history,self.strangers)]
        reader=getattr(self.app.data,'management_snapshot',None)
        snapshot=reader() if callable(reader) else dict(owners=self.app.data.owner_records(),
            events=self.app.data.events(200),strangers=self.app.data.stranger_summaries(200),revision=None)
        rows = snapshot['owners']
        for item in self.tree.get_children():
            self.tree.delete(item)
        for row in rows:
            self.tree.insert(
                "",
                "end",
                iid=row["owner_id"],
                values=(
                    row["owner_id"],
                    row["name"],
                    normalize_gender(row.get("gender")),
                    row["phone"] or "",
                    row["created_at"],
                    row.get("dense_descriptor") or row.get("descriptor") or "-",
                ),
            )
        self.count_label.configure(text="共 %d 位住户" % len(rows))

        events = snapshot['events']
        for item in self.history.get_children():
            self.history.delete(item)
        self._snap_paths.clear()
        self._history_records.clear()
        for event in events:
            event=dict(event)
            snap = event["snap_path"] or ""
            label = KIND_TEXT.get(event["kind"], event["kind"])
            who = event["name"] or event["owner_id"] or event["stranger_id"] or "-"
            item = self.history.insert(
                "",
                "end",
                iid='event-'+str(event['id']),
                values=(label, who, "%.2f" % float(event["score"]), event["event_time"], snap or "（无采集照）"),
            )
            self._history_records[item]=event
            if snap:
                self._snap_paths[item] = snap

        # 陌生人：按人聚合（同一个人来了 N 次也只占一行）
        for item in self.strangers.get_children():
            self.strangers.delete(item)
        self._stranger_snaps.clear()
        self._stranger_records.clear()
        summaries = snapshot['strangers']
        for row in summaries:
            keys = row.keys()
            sid = row["stranger_id"]
            snap = (row["face_path"] if "face_path" in keys else "") or ""
            item = self.strangers.insert(
                "",
                "end",
                iid='stranger-'+str(sid),
                values=(
                    sid,
                    int(row["hits"] or 0) if row["hits"] is not None else 0,
                    int(row["events"] or 0),
                    (row["first_event"] if "first_event" in keys else "") or row["created_at"] or "-",
                    (row["last_event"] if "last_event" in keys else "") or row["last_seen"] or "-",
                    (row["description"] if "description" in keys else "") or "-",
                    snap or "（无采集照）",
                ),
            )
            if snap:
                self._stranger_snaps[item] = snap
            self._stranger_records[item]=str(sid)
        self.count_label.configure(
            text="共 %d 位住户｜%d 位陌生人档案｜最近 %d 条事件" % (len(rows), len(summaries), len(events))
        )
        for tree,previous in zip((self.tree,self.history,self.strangers),selected):
            keep=[item for item in previous if tree.exists(item)]
            if keep:tree.selection_set(keep)
        self._cache_revision_seen=snapshot['revision']

    @staticmethod
    def _double_open(tree,event,action):
        item=tree.identify_row(event.y)
        if item:tree.selection_set(item);tree.focus(item);action()

    # ---------- 操作 ----------
    def selected(self):
        selection = self.tree.selection()
        return selection[0] if selection else None

    def show_detail(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo('住户详情','请先选中一位住户');return
        from .details import show_face_details
        show_face_details(self.app,'owner',owner_id)

    def open_photo(self) -> None:
        """打开选中住户最近的采集照（登记照在 data/snaps/ 下）。"""
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        from .details import show_face_details
        show_face_details(self.app,'owner',owner_id)

    def open_history_snap(self) -> None:
        selection = self.history.selection()
        if not selection:
            messagebox.showinfo('识别记录','请先选中一条识别记录');return
        record=self._history_records.get(selection[0])
        if record is not None:
            from .details import show_face_details
            show_face_details(self.app,'event',record['id'])

    def open_stranger_snap(self) -> None:
        selection = self.strangers.selection()
        if not selection:
            messagebox.showinfo('陌生人档案','请先选中一条陌生人档案');return
        identifier=self._stranger_records.get(selection[0])
        if identifier is not None:
            from .details import show_face_details
            show_face_details(self.app,'stranger',identifier)

    def _open_file(self, relative: str) -> None:
        from .details import show_face_details
        show_face_details(self.app,'photo',relative)

    def edit_selected(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        values = self.tree.item(owner_id, "values")
        name = simpledialog.askstring("改资料", "姓名", initialvalue=values[1], parent=self)
        if name is None:
            return
        if not name.strip():messagebox.showwarning('改资料','姓名不能为空');return
        phone = simpledialog.askstring("改资料", "电话", initialvalue=values[3], parent=self)
        if phone is None:return
        self._write('owner-edit',lambda:self.app.data.update_profile(owner_id,name.strip(),values[2],phone.strip()),'住户资料已更新')

    def delete_selected(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        if not messagebox.askyesno("删除确认", "确定删除住户 %s 及其人脸特征？" % owner_id):
            return
        self._write('owner-delete',lambda:self.app.data.delete_owner(owner_id),'住户已删除')

    def _write(self,name,action,success):
        self.status_label.configure(text='正在处理…')
        def run():
            try:
                if not action():raise RuntimeError('数据库操作失败，详见日志')
                self.app.post(lambda:self._write_done(success))
            except Exception as exc:self.app.post(lambda error=str(exc):self._write_done('操作失败：'+error))
        runner=getattr(self.app,'run_background',None)
        if runner:runner(name,run,'人脸资料操作失败')
        else:threading.Thread(target=run,name=name,daemon=True).start()

    def _write_done(self,message):
        if not self.winfo_exists():return
        self.status_label.configure(text=message);self.reload()
