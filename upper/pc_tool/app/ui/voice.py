"""Voice, text and camera controls with an API-only deployment mode."""
from __future__ import annotations
import tkinter as tk
import threading
from tkinter import ttk
from .base import Page
from app.services.tts_preferences import apply_tts_preferences,length_scale_to_rate,apply_hint_preference


_REPLY_ROUTES=(('auto','自动选择'),('local','本地模型（思考）'),('api','云端API（DeepSeek）'))


def reply_routes(config):
    """The deployed API-only policy cannot be bypassed by a stale selection."""
    return _REPLY_ROUTES[-1:] if getattr(config.llm,'api_only',False) else _REPLY_ROUTES


class VoicePage(Page):
    title='语音'

    def __init__(self,master,app):
        super().__init__(master,app)
        self.dialog=getattr(app,'dialog',None)
        self._tts_lock=threading.Lock();self._tts_pending=None;self._tts_worker_running=False
        self._tts_generation=0;self._tts_apply_after=None
        self._tts_catalog_busy=False;self._tts_catalog_loaded=False;self._tts_loading=True
        self._tts_message='拖动语速后自动保存；点击试听比较。'
        self._voice_items=[];self._speaker_items=[]
        self.columnconfigure(0,weight=1)
        self.rowconfigure(0,weight=1);self._wheel_bindings=[]
        self.canvas=tk.Canvas(self,highlightthickness=0);self.canvas.grid(row=0,column=0,sticky='nsew')
        scroll=ttk.Scrollbar(self,command=self.canvas.yview);scroll.grid(row=0,column=1,sticky='ns');self.canvas.configure(yscrollcommand=scroll.set)
        body=ttk.Frame(self.canvas);body.columnconfigure(0,weight=1);body.rowconfigure(3,weight=1,minsize=155)
        window=self.canvas.create_window((0,0),window=body,anchor='nw')
        body.bind('<Configure>',lambda event:self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>',lambda event:self.canvas.itemconfigure(window,width=event.width))
        control_title='语音对话 · DeepSeek API' if getattr(app.config.llm,'api_only',False) else '语音对话 · 本地即时 / API思考'
        self.control_frame=control=ttk.LabelFrame(body,text=control_title,padding=10)
        control.grid(row=0,column=0,sticky='ew')
        self._action_error=''
        buttons=[('开始语音对话',lambda:self._voice_action(lambda:self.dialog.listen(True,activate=True))),
                 ('暂停监听',lambda:self.dialog.listen(False)),
                 ('录音 5 秒',lambda:self._voice_action(self.dialog.record_once)),
                 ('停止回复',lambda:self.dialog.cancel())]
        for column,(text,command) in enumerate(buttons):
            ttk.Button(control,text=text,command=command if self.dialog else None,
                       state='normal' if self.dialog else 'disabled').grid(row=0,column=column,padx=4)
        self.state_label=ttk.Label(control,text='待命')
        self.state_label.grid(row=1,column=0,columnspan=4,sticky='w',pady=6)
        self.level_bar=ttk.Progressbar(control,maximum=100,length=350)
        self.level_bar.grid(row=2,column=0,columnspan=3,sticky='ew')
        self.level_label=ttk.Label(control,text='-90 dBFS')
        self.level_label.grid(row=2,column=3)
        ttk.Label(control,text='识别语言').grid(row=3,column=0,pady=4)
        self.language=ttk.Combobox(control,values=['auto','zh','en'],state='readonly',width=10)
        self.language.set(app.config.llm.asr_language)
        self.language.grid(row=3,column=1,sticky='w')
        self.language.bind('<<ComboboxSelected>>',self._select_language)
        self.wake_label=ttk.Label(control,text='等待唤醒：你好小杨',wraplength=400)
        self.wake_label.grid(row=3,column=2,columnspan=2,sticky='w',padx=6)
        self.continuous=tk.BooleanVar(value=not app.config.llm.require_wake_word)
        ttk.Checkbutton(control,text='免唤醒对话（关闭后先说“你好小杨”）',variable=self.continuous,
                        command=self._continuous_mode).grid(row=4,column=0,columnspan=4,sticky='w')
        self.hint_button=ttk.Button(control,text='语音识别提示：关',command=self.toggle_recognition_hints,
            state='normal' if getattr(app,'recognition_hints',None) else 'disabled')
        self.hint_button.grid(row=5,column=0,columnspan=2,sticky='w',pady=4)
        ttk.Label(control,text='状态持续不佳才提示；默认间隔120秒，对话与告警优先。',wraplength=620).grid(row=5,column=2,columnspan=2,sticky='w')

        text=ttk.LabelFrame(body,text='文字对话 / 画面提问',padding=10)
        text.grid(row=1,column=0,sticky='ew',pady=8)
        text.columnconfigure(0,weight=1)
        self.input_var=tk.StringVar()
        self.input_entry=ttk.Entry(text,textvariable=self.input_var)
        self.input_entry.grid(row=0,column=0,sticky='ew',padx=4)
        self.input_entry.bind('<Return>',lambda event:self.send())
        self.with_image=tk.BooleanVar(value=False)
        self.with_image_button=ttk.Checkbutton(text,text='附带当前画面',variable=self.with_image)
        self.with_image_button.grid(row=0,column=1)
        ttk.Button(text,text='发送',command=self.send).grid(row=0,column=2,padx=4)
        self.describe_button=ttk.Button(text,text='描述当前画面',command=self.describe_image)
        self.describe_button.grid(row=0,column=3)
        route=ttk.Frame(text);route.grid(row=1,column=0,columnspan=4,sticky='w',pady=(8,0))
        ttk.Label(route,text='回复模式').pack(side='left')
        self._route_codes=tuple(code for code,label in reply_routes(app.config))
        self.route=ttk.Combobox(route,state='readonly',width=21,
                              values=[label for code,label in reply_routes(app.config)])
        self.route.current(0);self.route.pack(side='left',padx=8)
        self.route.bind('<<ComboboxSelected>>',lambda event:self._select_route())
        self.route_label=ttk.Label(route,text='正在检查 DeepSeek 配置…',wraplength=620)
        self.route_label.pack(side='left')
        self.image_note=ttk.Label(text,text='',wraplength=1000,foreground='#555')
        self.image_note.grid(row=2,column=0,columnspan=4,sticky='w',pady=(4,0))

        sound=ttk.LabelFrame(body,text='TTS 语音输出（香橙派音频口 / USB 音箱）',padding=10)
        sound.grid(row=2,column=0,sticky='ew')
        self.sound_label=ttk.Label(sound,text=app.tts.status(),wraplength=260)
        self.sound_label.grid(row=0,column=0,sticky='w')
        ttk.Button(sound,text='试听当前设置',command=self.preview_tts).grid(row=0,column=1,padx=8)
        ttk.Button(sound,text='停止播放',command=app.tts.stop).grid(row=0,column=2)
        ttk.Button(sound,text='告警文案设置',command=self.open_alert_settings).grid(row=0,column=3,padx=8)
        choices=ttk.Frame(sound);choices.grid(row=1,column=0,columnspan=4,sticky='ew',pady=(8,0))
        choices.columnconfigure(6,weight=1)
        ttk.Label(choices,text='Piper音色').grid(row=0,column=0,sticky='w')
        self.tts_voice_combo=ttk.Combobox(choices,state='disabled',width=26,values=['正在读取音色…'])
        self.tts_voice_combo.current(0);self.tts_voice_combo.grid(row=0,column=1,padx=6,sticky='ew')
        self.tts_voice_combo.bind('<<ComboboxSelected>>',self._voice_selected)
        self.tts_speaker_combo=ttk.Combobox(choices,state='disabled',width=10,values=['默认说话人'])
        self.tts_speaker_combo.current(0);self.tts_speaker_combo.grid(row=0,column=2,padx=(0,4))
        self.tts_speaker_combo.bind('<<ComboboxSelected>>',lambda event:self._queue_tts_apply())
        ttk.Button(choices,text='刷新音色',command=self.refresh_tts_voices).grid(row=0,column=3,padx=4)
        ttk.Label(choices,text='语速').grid(row=0,column=4,padx=(8,3))
        self.tts_rate=tk.DoubleVar(value=length_scale_to_rate(app.config.tts.piper_length_scale))
        self.tts_rate_label=ttk.Label(choices,text='%.2f×'%self.tts_rate.get(),width=6)
        self.tts_rate_label.grid(row=0,column=5)
        self.tts_rate_scale=ttk.Scale(choices,from_=.4,to=2.,variable=self.tts_rate,
                                    command=self._rate_changed,length=190,state='disabled')
        self.tts_rate_scale.grid(row=0,column=6,sticky='ew',padx=4)
        ttk.Button(choices,text='1.0×',command=self.reset_tts_rate,width=5).grid(row=0,column=7)
        self.tts_pref_label=ttk.Label(sound,text=self._tts_message,wraplength=1000,foreground='#555')
        self.tts_pref_label.grid(row=2,column=0,columnspan=4,sticky='w',pady=(4,0))
        self._tts_loading=False
        ttk.Label(sound,text='麦克风（摄像头自带）').grid(row=3,column=0,sticky='w',pady=(8,0))
        self.mic_devices=self._mic_devices()
        self.mic_combo=ttk.Combobox(sound,state='readonly',width=34,
                                    values=['%s (%s)'%(n,d) for n,d in self.mic_devices])
        current=self._current_mic()
        for index,(name,dev) in enumerate(self.mic_devices):
            if dev==current: self.mic_combo.current(index); break
        self.mic_combo.grid(row=3,column=1,columnspan=2,sticky='w',padx=8,pady=(8,0))
        ttk.Button(sound,text='应用麦克风',command=self.apply_mic).grid(row=3,column=3,padx=4,pady=(8,0))
        ttk.Button(sound,text='测试麦克风(3秒)',command=self.test_mic).grid(row=4,column=0,columnspan=2,sticky='w',pady=4)
        self.mic_label=ttk.Label(sound,text='',wraplength=900)
        self.mic_label.grid(row=4,column=2,columnspan=2,sticky='w')
        self._mic_status=''

        result=ttk.LabelFrame(body,text='输入与朗读正文',padding=10)
        result.grid(row=3,column=0,sticky='nsew',pady=8)
        result.columnconfigure(0,weight=1)
        result.rowconfigure(1,weight=1)
        self.heard_label=ttk.Label(result,text='识别：',wraplength=950,justify='left')
        self.heard_label.grid(row=0,column=0,sticky='ew',pady=6)
        self.answer=tk.Text(result,wrap='word',height=4,state='disabled')
        self.answer.grid(row=1,column=0,sticky='nsew')
        self.error_label=ttk.Label(result,text='',foreground='#b42318',wraplength=950)
        self.error_label.grid(row=2,column=0,sticky='w')
        exported=ttk.Frame(result);exported.grid(row=3,column=0,sticky='ew');exported.columnconfigure(0,weight=1)
        self.ai_export_path=tk.StringVar()
        ttk.Entry(exported,textvariable=self.ai_export_path,state='readonly').grid(row=0,column=0,sticky='ew')
        ttk.Button(exported,text='复制AI导出路径',command=self.copy_ai_export_path).grid(row=0,column=1,padx=4)
        ttk.Button(exported,text='查询明细',command=self.open_business_details).grid(row=0,column=2,padx=4)
        self._last_answer=None
        self.dialog_help=ttk.Label(body,text='',wraplength=950)
        self.dialog_help.grid(row=4,column=0,sticky='w')
        self._sync_reply_controls()

    def open_business_details(self):
        from tkinter.scrolledtext import ScrolledText
        from app.services.business_evidence import readable_evidence,technical_evidence
        state=self.dialog.snapshot() if self.dialog else {}
        details=state.get('business_details')
        if not details:
            self._action_error='当前没有业务查询明细，请先查询识别记录或考勤。';return
        win=tk.Toplevel(self);win.title('查询依据与执行结果');win.geometry('900x600')
        view=ScrolledText(win,wrap='word',height=15);view.pack(fill='both',expand=True,padx=10,pady=8)
        view.insert('end',readable_evidence(details));view.configure(state='disabled')
        technical=ScrolledText(win,wrap='word',height=9)
        technical.insert('end',technical_evidence(details));technical.configure(state='disabled')
        opened=tk.BooleanVar(value=False)
        def toggle():
            if opened.get():technical.pack(fill='both',expand=True,padx=10,pady=6)
            else:technical.pack_forget()
        ttk.Checkbutton(win,text='展开技术明细',variable=opened,command=toggle).pack(anchor='w',padx=10,pady=5)

    def on_show(self):
        self._tts_loading=True
        self.tts_rate.set(length_scale_to_rate(self.app.config.tts.piper_length_scale))
        self.tts_rate_label.configure(text='%.2f×'%self.tts_rate.get())
        self._tts_loading=False
        self._sync_reply_controls()
        self.start_tick(100,self.refresh)
        if not self._tts_catalog_loaded:self.refresh_tts_voices()
        elif hasattr(self,'_last_voice_catalog'):self._accept_voice_catalog(self._last_voice_catalog)
        self._update_hint_button()
        for sequence in ('<MouseWheel>','<Button-4>','<Button-5>'):
            self._wheel_bindings.append((sequence,self.winfo_toplevel().bind(sequence,self._wheel,add='+')))

    def on_hide(self):
        for sequence,identifier in self._wheel_bindings:
            self.winfo_toplevel().unbind(sequence,identifier)
        self._wheel_bindings=[]
        if self._tts_apply_after is not None:
            self.after_cancel(self._tts_apply_after);self._tts_apply_after=None
            self._queue_tts_apply()
        super().on_hide()

    def _wheel(self,event):
        if not self.winfo_ismapped():return
        direction=-1 if getattr(event,'num',None)==4 or getattr(event,'delta',0)>0 else 1
        self.canvas.yview_scroll(direction*3,'units');return 'break'

    def _update_hint_button(self):
        enabled=self.app.config.tts.recognition_hints_enabled
        self.hint_button.configure(text='语音识别提示：'+('开' if enabled else '关'))

    def toggle_recognition_hints(self):
        if not getattr(self.app,'recognition_hints',None):return
        enabled=not self.app.config.tts.recognition_hints_enabled
        self.hint_button.configure(state='disabled',text='语音识别提示：正在保存…')
        def done(error=None):
            if not self.winfo_exists():return
            self.hint_button.configure(state='normal');self._update_hint_button()
            if error:self._action_error='提示开关保存失败：'+error
        def run():
            try:apply_hint_preference(self.app,enabled);self.app.post(done,critical=True)
            except Exception as exc:self.app.post(lambda error=str(exc):done(error),critical=True)
        if not self.app.run_background('recognition-hint-setting',run):done('上一项开关操作仍在执行')

    def copy_ai_export_path(self):
        path=self.ai_export_path.get()
        if not path:self._action_error='尚未生成考勤导出文件，请先提出导出请求';return
        self.clipboard_clear();self.clipboard_append(path);self._action_error='导出文件路径已复制'

    def _rate_changed(self,value):
        self.tts_rate_label.configure(text='%.2f×'%float(value))
        if self._tts_loading:return
        if self._tts_apply_after is not None:self.after_cancel(self._tts_apply_after)
        self._tts_apply_after=self.after(350,self._queue_tts_apply)

    def reset_tts_rate(self):
        self.tts_rate.set(1.);self._rate_changed(1.)

    def refresh_tts_voices(self):
        if self._tts_catalog_busy:return
        reader=getattr(self.app.tts,'voice_catalog',None)
        if reader is None:
            self._tts_message='当前播报服务不支持音色列表';return
        self._tts_catalog_busy=True;self._tts_message='正在扫描已安装的音色…'
        def run():
            try:
                data=reader()
                self.app.post(lambda:self._accept_voice_catalog(data))
            except Exception as exc:
                self._tts_message='音色读取失败：'+str(exc)
            finally:self._tts_catalog_busy=False
        threading.Thread(target=run,name='tts-voice-catalog',daemon=True).start()

    def _accept_voice_catalog(self,data):
        if bool(getattr(self.app,'_closing',False)):return
        models=data.get('voices',[]) if isinstance(data,dict) else []
        self._last_voice_catalog=data
        self._voice_items=[dict(id='auto',name='自动选择（按语言）',speakers=[dict(id=0,name='默认')])]+models
        self.tts_voice_combo.configure(values=[str(item.get('name') or item['id']) for item in self._voice_items],state='readonly')
        chosen=getattr(self.app.config.tts,'piper_voice','auto')
        index=next((i for i,item in enumerate(self._voice_items) if item['id']==chosen),-1)
        self._tts_loading=True
        if index>=0:
            self.tts_voice_combo.current(index);self._set_speaker_choices()
            self.tts_rate_scale.configure(state='normal')
            self._tts_message='已发现%d个音色；0.4×～2.0×，拖动后自动保存。'%len(models)
        else:
            self.tts_voice_combo.set('当前音色不可用，请重新选择')
            self.tts_rate_scale.configure(state='disabled')
            self._tts_message='已保存的音色未找到，请选择已安装音色。'
        self._tts_loading=False;self._tts_catalog_loaded=True

    def _set_speaker_choices(self):
        index=self.tts_voice_combo.current()
        if not 0<=index<len(self._voice_items):return
        self._speaker_items=self._voice_items[index].get('speakers') or [dict(id=0,name='默认')]
        labels=[str(item.get('name') or '说话人%s'%item['id']) for item in self._speaker_items]
        self.tts_speaker_combo.configure(values=labels,state='readonly' if len(labels)>1 else 'disabled')
        chosen=getattr(self.app.config.tts,'piper_speaker_id',0)
        selected=next((i for i,item in enumerate(self._speaker_items) if item['id']==chosen),0)
        self.tts_speaker_combo.current(selected)

    def _voice_selected(self,event=None):
        self._set_speaker_choices();self.tts_rate_scale.configure(state='normal')
        self._queue_tts_apply()

    def preview_tts(self):
        self._queue_tts_apply(preview=True)

    def _queue_tts_apply(self,preview=False):
        self._tts_apply_after=None
        index=self.tts_voice_combo.current();speaker=self.tts_speaker_combo.current()
        if not 0<=index<len(self._voice_items) or not 0<=speaker<len(self._speaker_items):
            self._tts_message='请等待音色列表加载后选择音色';return
        voice=self._voice_items[index]
        values=(float(self.tts_rate.get()),str(voice['id']),int(self._speaker_items[speaker]['id']),bool(preview),
                'Hello. This is the selected voice.' if voice.get('language')=='en' else '你好，这是当前音色和语速。')
        with self._tts_lock:
            self._tts_generation+=1;self._tts_pending=(self._tts_generation,values)
            if self._tts_worker_running:return
            self._tts_worker_running=True
        self._tts_message='正在应用语速和音色…'
        threading.Thread(target=self._apply_tts_pending,name='tts-preferences',daemon=True).start()

    def _apply_tts_pending(self):
        while True:
            with self._tts_lock:
                pending=self._tts_pending;self._tts_pending=None
                if pending is None:self._tts_worker_running=False;return
            if bool(getattr(self.app,'_closing',False)):
                with self._tts_lock:self._tts_pending=None;self._tts_worker_running=False
                return
            generation,(rate,voice,speaker,preview,text)=pending
            try:
                apply_tts_preferences(self.app,rate,voice,speaker)
                if generation!=self._tts_generation:continue
                self._tts_message='已保存：%.2f×；%s'%(rate,'按语言自动选音色' if voice=='auto' else voice)
                if preview:
                    if self.app.tts.say(text):self._tts_message+='；试听已入队'
                    else:self._tts_message+='；试听未入队，请检查播报状态'
            except Exception as exc:
                if generation==self._tts_generation:self._tts_message='应用失败：'+str(exc)

    # ---------- 告警文案设置（子窗口，可回退） ----------
    def _classes_path(self):
        from pathlib import Path
        return Path(__file__).resolve().parents[2] / 'safety_classes.json'

    def _load_classes(self):
        import json
        try:
            return json.loads(self._classes_path().read_text('utf-8')).get('classes', [])
        except Exception:
            return []

    def _voice_action(self, action):
        """Microphone startup and cache generation must never block Tk."""
        self._action_error=''
        def run():
            try:action()
            except Exception as exc:self._action_error=str(exc)
        if not self.app.run_background('voice-ui-action',run):
            self._action_error='上一项语音操作仍在进行，请稍候'

    def _select_language(self,event=None):
        language=self.language.get()
        cfg=self.app.config
        if cfg.llm.asr_backend=='vosk' and language in ('auto','en'):
            from pathlib import Path
            model=Path(cfg.llm.asr_en_model_dir)
            if not model.is_absolute():model=cfg.root_dir()/model
            if not model.is_dir():
                self.language.set(cfg.llm.asr_language)
                self._action_error='英文Vosk模型尚未安装，请先使用中文识别';return
        cfg.llm.asr_language=language
        self._voice_action(cfg.save)

    def open_alert_settings(self):
        win = tk.Toplevel(self)
        win.title('告警文案设置')
        win.geometry('660x380')
        win.transient(self.winfo_toplevel())
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='刀具/危险目标告警文案（保存后自动重新生成语音缓存，无需重启）',
                  wraplength=620).pack(anchor='w', pady=(0, 8))
        entries = {}
        for c in self._load_classes():
            box = ttk.LabelFrame(frame, text='%s（class %s）' % (
                c.get('display_name', c.get('model_name', '')), c.get('id')), padding=6)
            box.pack(fill='x', pady=4)
            var = tk.StringVar(value=c.get('phrase', ''))
            ttk.Entry(box, textvariable=var).pack(fill='x')
            entries[int(c['id'])] = var
        if not entries:
            ttk.Label(frame, text='未找到可配置的类别（safety_classes.json 为空）').pack(anchor='w')
        status = ttk.Label(frame, text='', foreground='#0b6e4f', wraplength=620)
        status.pack(anchor='w', pady=(6, 0))
        btns = ttk.Frame(frame)
        btns.pack(fill='x', pady=8)

        def set_status(text):
            def update():
                if win.winfo_exists():status.configure(text=text)
            self.app.post(update)

        def preview():
            alerts = getattr(self.app, 'alerts', None)
            if alerts is None:
                status.configure(text='告警缓存未就绪'); return
            for cid, var in entries.items():
                text = var.get().strip()
                if not text: continue
                status.configure(text='正在准备试听…')
                def play(cid=cid,text=text):
                    try:
                        ok=alerts.play(self.app.tts,cid,text)
                        set_status('试听已入队' if ok else '试听未入队，请检查播报服务')
                    except Exception as exc:set_status('试听失败：'+str(exc))
                if not self.app.run_background('alert-phrase-preview',play):status.configure(text='试听准备中，请稍候')
                break
            else:status.configure(text='请先填写一条告警文案')

        def save():
            mapping = {cid: v.get().strip() for cid, v in entries.items()}
            status.configure(text='正在保存并生成语音缓存…')
            def regenerate():
                import json,os,tempfile
                path=self._classes_path();temporary=None
                try:
                    data=json.loads(path.read_text('utf-8'))
                    for c in data.get('classes',[]):
                        if int(c['id']) in mapping:c['phrase']=mapping[int(c['id'])]
                    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,encoding='utf-8',delete=False) as stream:
                        temporary=stream.name;json.dump(data,stream,ensure_ascii=False,indent=2)
                    os.replace(temporary,path);temporary=None
                    alerts=getattr(self.app,'alerts',None)
                    if alerts is None:set_status('文案已保存；告警缓存服务尚未就绪');return
                    alerts.set_phrases(mapping);result=alerts.regenerate(mapping)
                    failed=[str(cid) for cid,value in result.items() if mapping.get(cid) and not value]
                    set_status('文案已保存；部分缓存生成失败：'+','.join(failed) if failed else '已保存并生成语音缓存')
                except Exception as exc:set_status('保存或生成失败：'+str(exc))
                finally:
                    if temporary:
                        from pathlib import Path
                        Path(temporary).unlink(missing_ok=True)
            if not self.app.run_background('alert-phrase-save',regenerate):status.configure(text='上一轮缓存仍在生成，请稍候')

        ttk.Button(btns, text='试听', command=preview).pack(side='left', padx=4)
        ttk.Button(btns, text='保存并重新生成', command=save).pack(side='left', padx=4)
        ttk.Button(btns, text='返回', command=win.destroy).pack(side='right', padx=4)
        win.protocol('WM_DELETE_WINDOW', win.destroy)


    # ---------- 麦克风（摄像头自带） ----------
    def _mic_devices(self):
        audio = getattr(self.app, 'audio', None)
        try:
            return audio.devices() if audio is not None else []
        except Exception:
            return []

    def _current_mic(self):
        audio = getattr(self.app, 'audio', None)
        return getattr(audio, 'device', '') if audio is not None else ''

    def apply_mic(self):
        devices = self.mic_devices
        index = self.mic_combo.current()
        if index < 0 or index >= len(devices):
            self._mic_status = '请先选择麦克风设备'
            return
        name, dev = devices[index]
        self._mic_status='正在切换麦克风…'
        def apply():
            try:
                self.app.stop_audio()
                self.app.config.serial.mic_device = dev
                self.app.config.save()
                if getattr(self.app, 'audio', None) is not None:self.app.audio.device = dev
                ok = self.app.start_audio()
                self._mic_status = ('已应用：%s (%s)' % (name, dev)) if ok else '启动失败，检查设备是否被占用'
            except Exception as exc:self._mic_status = '应用失败：%s' % exc
        if not self.app.run_background('microphone-change',apply):self._mic_status='麦克风正在切换，请稍候'

    def test_mic(self):
        import threading, time
        self._mic_status = '录音中… 请对摄像头麦克风说话'
        def run():
            try:
                if not self.app.start_audio():
                    self._mic_status='麦克风启动失败，未开始测试';return
            except Exception as exc:
                self._mic_status = '启动收音失败：%s' % exc
                return
            time.sleep(3.5)
            audio = getattr(self.app, 'audio', None)
            if audio is None:
                self._mic_status = '麦克风服务未初始化'
                return
            level = audio.level()
            path = audio.save_last(3.0, self.app.config.root_dir() / 'logs' / 'dialog-tmp')
            if not path:
                self._mic_status = '没有录到音频（设备 %s），检查麦克风' % getattr(audio, 'device', '')
                return
            text, backend = '', ''
            try:
                text, backend = audio.transcribe(path, self.app.config.serial.asr_model_dir)
            except Exception as exc:
                text = '（转写失败：%s）' % exc
            self._mic_status = '设备 %s｜%.0f dBFS｜ASR[%s]：%s' % (
                getattr(audio, 'device', ''), float(level.get('dbfs', -90)),
                backend or '无', text or '（未识别到文字）')
        threading.Thread(target=run, name='mic-test', daemon=True).start()

    def _selected_route(self):
        if getattr(self.app.config.llm,'api_only',False):return 'api'
        codes=tuple(code for code,label in reply_routes(self.app.config))
        index=max(0,min(len(codes)-1,self.route.current()))
        return codes[index]

    def _sync_reply_controls(self,selected=None):
        choices=reply_routes(self.app.config)
        codes=tuple(code for code,label in choices)
        api_only=bool(getattr(self.app.config.llm,'api_only',False))
        if codes!=self._route_codes:
            self.route.configure(values=[label for code,label in choices]);self._route_codes=codes
        selected='api' if api_only else selected
        if selected in codes:
            index=codes.index(selected)
            if self.route.current()!=index:self.route.current(index)
        policy=(api_only,bool(self.app.config.llm.api_allow_images))
        if getattr(self,'_last_reply_policy',None)==policy:return
        self._last_reply_policy=policy
        self.route.configure(state='disabled' if api_only else 'readonly')
        image_blocked=api_only and not self.app.config.llm.api_allow_images
        self.with_image_button.configure(state='disabled' if image_blocked else 'normal')
        if image_blocked:self.with_image.set(False)
        self.describe_button.configure(text='画面接入说明' if image_blocked else '描述当前画面')
        self.image_note.configure(text='当前API未开启画面接入，可直接询问本地检测状态。' if image_blocked else '')
        self.control_frame.configure(text='语音对话 · DeepSeek API' if api_only else '语音对话 · 本地即时 / API思考')
        first=('对话生成统一使用DeepSeek API；接口不可用时请检查网络和API配置。' if api_only else
               '自动模式优先本地回复；复杂对话按配置使用DeepSeek，也可手动选择回复模式。')
        self.dialog_help.configure(text=first+'\n先说“你好小杨”，唤醒后可连续提问；回复播放结束后重新计时。说“再见”结束本轮。播放时暂停识别以减少回声。')

    def _select_route(self):
        if self.dialog:self.dialog.set_reply_route(self._selected_route())

    def _continuous_mode(self):
        self.app.config.llm.require_wake_word=not self.continuous.get()
        self.app.config.llm.voice_enabled=True
        def apply():
            self.app.config.save()
            if self.dialog:self.dialog.listen(True)
        self._voice_action(apply)

    def send(self):
        text=self.input_var.get().strip()
        route=self._selected_route()
        if (getattr(self.app.config.llm,'api_only',False) and self.with_image.get()
                and not self.app.config.llm.api_allow_images):
            self._action_error='当前API未开启画面接入，请取消附带画面后发送文字。';return
        self._action_error=''
        if self.dialog and self.dialog.submit(text,with_image=self.with_image.get(),route=route):
            self.input_var.set('')

    def describe_image(self):
        if getattr(self.app.config.llm,'api_only',False) and not self.app.config.llm.api_allow_images:
            self._action_error='当前API未开启画面接入，可查询本地检测状态。';return
        self._action_error=''
        if self.dialog:self.dialog.submit('请用一句中文描述当前画面。',with_image=True,route=self._selected_route())

    def refresh(self):
        state=self.dialog.snapshot() if self.dialog else dict(stage='待命',listening=False,heard='',answer='',error='',latency=0)
        self._sync_reply_controls(state.get('reply_route','auto'))
        if not state.get('listening'):wake='监听已暂停'
        elif not state.get('wake_required',self.app.config.llm.require_wake_word):wake='免唤醒对话'
        elif not state.get('awake'):wake='等待唤醒：你好小杨'
        elif state.get('wake_holding'):wake='已唤醒，回复结束后可继续提问'
        else:wake='已唤醒，可继续提问：剩余%d秒'%int(state.get('wake_remaining_seconds',0))
        self.wake_label.configure(text=wake)
        hint=state.get('qwen_preprocess') or {}
        if hint and hint.get('stage')!='未启用':
            wake+='｜千问：'+str(hint.get('stage',''))
            if hint.get('label'):wake+='（仅辅助）'
            self.wake_label.configure(text=wake)
        self.state_label.configure(text='{}｜{}｜{}｜情绪 {}｜识别收尾 {:.1f}s / 首文字 {:.1f}s / 首句入队 {:.1f}s'.format(
            state['stage'],'自动监听中' if state['listening'] else '自动监听暂停',
            state.get('source','DeepSeek API' if getattr(self.app.config.llm,'api_only',False) else '本地模型'),state.get('mood_val',0),state.get('asr_seconds',0),
            state.get('first_text_seconds',0),state.get('first_sentence_seconds',0)))
        ready,note=self.dialog.client.api_status() if self.dialog else (False,'对话服务未启动')
        self.route_label.configure(text=state.get('route_note') or note)
        db=float(self.app.audio_level().get('dbfs',-90))
        self.level_bar.configure(value=max(0,min(100,(db+60)/60*100)))
        acoustic=self.app.audio_level()
        quality=' / 信噪{:.0f}dB'.format(acoustic['snr_db']) if 'snr_db' in acoustic else ''
        self.level_label.configure(text='{:.0f} dBFS{}'.format(db,quality))
        self.heard_label.configure(text='输入 / 识别：'+(state.get('heard_partial') or state['heard']))
        if state['answer']!=self._last_answer:
            self.answer.configure(state='normal')
            self.answer.delete('1.0','end')
            self.answer.insert('end',state['answer'])
            self.answer.configure(state='disabled')
            self._last_answer=state['answer']
        hints=getattr(self.app,'recognition_hints',None)
        hint_error=''
        if hints and self.app.config.tts.recognition_hints_enabled:
            hint_error=hints.snapshot().get('error','')
        self.error_label.configure(text=self._action_error or state['error'] or hint_error)
        if state.get('export_path'):self.ai_export_path.set(state['export_path'])
        self.sound_label.configure(text=self.app.tts.status())
        self.tts_pref_label.configure(text=self._tts_message)
        if hasattr(self,'mic_label'): self.mic_label.configure(text=self._mic_status)
