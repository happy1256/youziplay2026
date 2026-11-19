"""Local bilingual voice, text and camera conversation page."""
from __future__ import annotations
import tkinter as tk
from tkinter import ttk
from .base import Page


class VoicePage(Page):
    title='语音'

    def __init__(self,master,app):
        super().__init__(master,app)
        self.dialog=getattr(app,'dialog',None)
        self.columnconfigure(0,weight=1)
        self.rowconfigure(3,weight=1)
        control=ttk.LabelFrame(self,text='语音对话 · 本地即时 / API思考',padding=10)
        control.grid(row=0,column=0,sticky='ew')
        buttons=[('开始语音对话',lambda:self.dialog.listen(True,activate=True)),
                 ('暂停监听',lambda:self.dialog.listen(False)),
                 ('录音 5 秒',lambda:self.dialog.record_once()),
                 ('停止回复',lambda:self.dialog.cancel())]
        for column,(text,command) in enumerate(buttons):
            ttk.Button(control,text=text,command=command if self.dialog else None).grid(row=0,column=column,padx=4)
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
        self.language.bind('<<ComboboxSelected>>',lambda event:setattr(app.config.llm,'asr_language',self.language.get()))
        self.continuous=tk.BooleanVar(value=not app.config.llm.require_wake_word)
        ttk.Checkbutton(control,text='自动连续对话（免唤醒）',variable=self.continuous,
                        command=self._continuous_mode).grid(row=4,column=0,columnspan=4,sticky='w')

        text=ttk.LabelFrame(self,text='文字对话 / 画面提问',padding=10)
        text.grid(row=1,column=0,sticky='ew',pady=8)
        text.columnconfigure(0,weight=1)
        self.input_var=tk.StringVar()
        self.input_entry=ttk.Entry(text,textvariable=self.input_var)
        self.input_entry.grid(row=0,column=0,sticky='ew',padx=4)
        self.input_entry.bind('<Return>',lambda event:self.send())
        self.with_image=tk.BooleanVar(value=False)
        ttk.Checkbutton(text,text='附带当前画面',variable=self.with_image).grid(row=0,column=1)
        ttk.Button(text,text='发送',command=self.send).grid(row=0,column=2,padx=4)
        ttk.Button(text,text='描述当前画面',command=self.describe_image).grid(row=0,column=3)
        route=ttk.Frame(text);route.grid(row=1,column=0,columnspan=4,sticky='w',pady=(8,0))
        ttk.Label(route,text='回复模式').pack(side='left')
        self.route=ttk.Combobox(route,state='readonly',width=21,
                              values=['自动选择','即时回复（本地）','思考对话（DeepSeek API）'])
        self.route.current(0);self.route.pack(side='left',padx=8)
        self.route.bind('<<ComboboxSelected>>',lambda event:self._select_route())
        self.route_label=ttk.Label(route,text='正在检查 DeepSeek 配置…',wraplength=620)
        self.route_label.pack(side='left')

        sound=ttk.LabelFrame(self,text='TTS 语音输出（香橙派音频口 / USB 音箱）',padding=10)
        sound.grid(row=2,column=0,sticky='ew')
        self.sound_label=ttk.Label(sound,text=app.tts.status(),wraplength=900)
        self.sound_label.grid(row=0,column=0,sticky='w')
        ttk.Button(sound,text='低音量测试',command=lambda:app.tts.say('你好，Hello。')).grid(row=0,column=1,padx=8)
        ttk.Button(sound,text='停止播放',command=app.tts.stop).grid(row=0,column=2)
        ttk.Button(sound,text='告警文案设置',command=self.open_alert_settings).grid(row=0,column=3,padx=8)
        ttk.Label(sound,text='麦克风（摄像头自带）').grid(row=1,column=0,sticky='w',pady=(8,0))
        self.mic_devices=self._mic_devices()
        self.mic_combo=ttk.Combobox(sound,state='readonly',width=34,
                                    values=['%s (%s)'%(n,d) for n,d in self.mic_devices])
        current=self._current_mic()
        for index,(name,dev) in enumerate(self.mic_devices):
            if dev==current: self.mic_combo.current(index); break
        self.mic_combo.grid(row=1,column=1,columnspan=2,sticky='w',padx=8,pady=(8,0))
        ttk.Button(sound,text='应用麦克风',command=self.apply_mic).grid(row=1,column=3,padx=4,pady=(8,0))
        ttk.Button(sound,text='测试麦克风(3秒)',command=self.test_mic).grid(row=2,column=0,columnspan=2,sticky='w',pady=4)
        self.mic_label=ttk.Label(sound,text='',wraplength=900)
        self.mic_label.grid(row=2,column=2,columnspan=2,sticky='w')
        self._mic_status=''

        result=ttk.LabelFrame(self,text='输入与朗读正文',padding=10)
        result.grid(row=3,column=0,sticky='nsew',pady=8)
        result.columnconfigure(0,weight=1)
        result.rowconfigure(1,weight=1)
        self.heard_label=ttk.Label(result,text='识别：',wraplength=950,justify='left')
        self.heard_label.grid(row=0,column=0,sticky='ew',pady=6)
        self.answer=tk.Text(result,wrap='word',height=9,state='disabled')
        self.answer.grid(row=1,column=0,sticky='nsew')
        self.error_label=ttk.Label(result,text='',foreground='#b42318',wraplength=950)
        self.error_label.grid(row=2,column=0,sticky='w')
        self._last_answer=None
        ttk.Label(self,text='先说“你好小杨”；边收音边识别。问候直接用预设声音；问题先短回应，再读DeepSeek最终答案。\n'
                  '播放时暂停识别以减少回声；可停止播放再提问。DeepSeek画面上传默认关闭。',
                  wraplength=950).grid(row=4,column=0,sticky='w')

    def on_show(self): self.start_tick(100,self.refresh)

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

        def preview():
            alerts = getattr(self.app, 'alerts', None)
            if alerts is None:
                status.configure(text='告警缓存未就绪'); return
            for cid, var in entries.items():
                text = var.get().strip()
                if not text: continue
                try:
                    alerts.play(self.app.tts, cid, text)
                    status.configure(text='试听已入队（首次会即时合成，之后走缓存）')
                except Exception as exc:
                    status.configure(text='试听失败：%s' % exc)
                break

        def save():
            import json
            path = self._classes_path()
            try:
                data = json.loads(path.read_text('utf-8'))
            except Exception:
                status.configure(text='读取配置失败'); return
            for c in data.get('classes', []):
                if int(c['id']) in entries:
                    c['phrase'] = entries[int(c['id'])].get().strip()
            try:
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2), 'utf-8')
            except Exception as exc:
                status.configure(text='保存失败：%s' % exc); return
            mapping = {cid: v.get().strip() for cid, v in entries.items()}
            alerts = getattr(self.app, 'alerts', None)
            if alerts is not None:
                alerts.set_phrases(mapping)
                alerts.regenerate(mapping)
            status.configure(text='已保存并重新生成语音缓存')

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
        devices = self._mic_devices()
        index = self.mic_combo.current()
        if index < 0 or index >= len(devices):
            self._mic_status = '请先选择麦克风设备'
            return
        name, dev = devices[index]
        try:
            self.app.stop_audio()
            self.app.config.serial.mic_device = dev
            try:
                self.app.config.save()
            except Exception:
                pass
            if getattr(self.app, 'audio', None) is not None:
                self.app.audio.device = dev
            ok = self.app.start_audio()
            self._mic_status = ('已应用：%s (%s)' % (name, dev)) if ok else '启动失败，检查设备是否被占用'
        except Exception as exc:
            self._mic_status = '应用失败：%s' % exc

    def test_mic(self):
        import threading, time
        self._mic_status = '录音中… 请对摄像头麦克风说话'
        def run():
            try:
                self.app.start_audio()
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

    def _select_route(self):
        if self.dialog: self.dialog.reply_route=('auto','local','api')[max(0,self.route.current())]

    def _continuous_mode(self):
        self.app.config.llm.require_wake_word=not self.continuous.get()
        self.app.config.llm.voice_enabled=True
        try:self.app.config.save()
        except OSError:pass
        if self.dialog:self.dialog.listen(True)

    def send(self):
        text=self.input_var.get().strip()
        route=('auto','local','api')[max(0,self.route.current())]
        if self.dialog and self.dialog.submit(text,with_image=self.with_image.get(),route=route):
            self.input_var.set('')

    def describe_image(self):
        if self.dialog: self.dialog.submit('请用一句中文描述当前画面。',with_image=True)

    def refresh(self):
        state=self.dialog.snapshot() if self.dialog else dict(stage='待命',listening=False,heard='',answer='',error='',latency=0)
        self.state_label.configure(text='{}｜{}｜{}｜情绪 {}｜识别收尾 {:.1f}s / 首文字 {:.1f}s / 首句入队 {:.1f}s'.format(
            state['stage'],'自动监听中' if state['listening'] else '自动监听暂停',
            state.get('source','本地模型'),state.get('mood_val',0),state.get('asr_seconds',0),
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
        self.error_label.configure(text=state['error'])
        self.sound_label.configure(text=self.app.tts.status())
        if hasattr(self,'mic_label'): self.mic_label.configure(text=self._mic_status)
