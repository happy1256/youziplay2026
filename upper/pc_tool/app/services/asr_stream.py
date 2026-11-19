"""Decode existing microphone PCM during speech; no microphone/file/network ownership."""
import json,queue,re,threading,time


class StreamingVosk:
    def __init__(self,models,language,normalize,on_partial=None):
        self._cancel=threading.Event();self._ended=threading.Event()
        self._lock=threading.Lock();self._queues=[];self._done=[];self._results=[];self._errors=[]
        self._partials={};self._normalize=normalize;self._on_partial=on_partial
        self.started=time.monotonic();self.finished_at=None
        self.confidence=None;self.selected_language=None
        self.languages=('zh','en') if language=='auto' else (language,)
        for lang in self.languages:
            incoming=queue.Queue(maxsize=128);done=threading.Event()
            self._queues.append(incoming);self._done.append(done)
            threading.Thread(target=self._decode,args=(lang,models[lang][1],incoming,done),
                             name='asr-stream-'+lang,daemon=True).start()

    def feed(self,pcm):
        if self._cancel.is_set() or self._ended.is_set():return False
        if not pcm:return True
        data=self._normalize(pcm)
        for pending in self._queues:
            try:pending.put_nowait(data)
            except queue.Full:
                self.fail('语音识别跟不上采集速度，请缩短一句话');return False
        return True

    def fail(self,message):
        with self._lock:self._errors.append(message)
        self._cancel.set();self._ended.set()

    def end(self):self._ended.set()
    def close(self):self._cancel.set();self._ended.set()

    def _decode(self,language,model,incoming,done):
        try:
            import vosk
            recognizer=vosk.KaldiRecognizer(model,16000);recognizer.SetWords(True)
            words=[];last_partial=0.
            while not self._cancel.is_set():
                try:data=incoming.get(timeout=.04)
                except queue.Empty:
                    if self._ended.is_set():break
                    continue
                if recognizer.AcceptWaveform(data):words+=json.loads(recognizer.Result()).get('result',[])
                if self._on_partial and time.monotonic()-last_partial>=.25:
                    last_partial=time.monotonic()
                    value=json.loads(recognizer.PartialResult()).get('partial','')
                    with self._lock:
                        self._partials[language]=value
                        shown=self._partials.get('zh') or self._partials.get('en') or ''
                    if shown:self._on_partial(shown)
            if not self._cancel.is_set():
                words+=json.loads(recognizer.FinalResult()).get('result',[])
                if words:
                    confidence=sum(item.get('conf',0.) for item in words)/len(words)
                    text=' '.join(item['word'] for item in words)
                    if language=='zh':text=re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])','',text)
                    with self._lock:self._results.append((confidence,text,language))
        except Exception:
            with self._lock:self._errors.append('本地流式语音识别失败')
        finally:done.set()

    def finish(self,cancelled=lambda:False,timeout=12.):
        self.end();deadline=time.monotonic()+timeout
        while not all(event.is_set() for event in self._done):
            if cancelled():self.close();return ''
            if self._cancel.is_set():
                with self._lock:
                    if self._errors:raise RuntimeError(self._errors[0])
                return ''
            if time.monotonic()>=deadline:
                self.close();raise RuntimeError('本地识别结束等待超时，请缩短一句话')
            self._cancel.wait(.02)
        self.finished_at=time.monotonic()
        if cancelled():return ''
        with self._lock:
            if self._errors:raise RuntimeError(self._errors[0])
            if not self._results:return ''
            score,text,language=max(self._results)
        self.confidence=score;self.selected_language=language
        return text if score>=.30 else ''
