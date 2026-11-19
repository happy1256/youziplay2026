"""Bounded TTS queue with real ALSA completion/error reporting."""
from __future__ import annotations
import queue
import re
import subprocess
import tempfile
import threading
import wave
import audioop
import io
import json
import shutil
import urllib.request
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from app.services.tts import Speaker


class QueuedSpeaker(Speaker):
    def __init__(self,*args,**kwargs):
        self.piper_endpoint=(kwargs.pop('piper_endpoint','http://127.0.0.1:8179') or '').rstrip('/')
        self.piper_length_scale=float(kwargs.pop('piper_length_scale',1.25))
        self.rvc_enabled=bool(kwargs.pop('rvc_enabled',False))
        self.rvc_endpoint=(kwargs.pop('rvc_endpoint','http://127.0.0.1:8180') or '').rstrip('/')
        super().__init__(*args,**kwargs)
        self._queue=queue.Queue(maxsize=8)
        self._done=threading.Event()
        self._revision=0
        self._active=False
        self._route_ready=False
        self._alerts=queue.Queue(maxsize=8)
        self._preempt=threading.Event()
        self._resume_job=None
        self._interrupted=False
        self._last_alert_finished=-1e9
        self._processes=set()
        self.alert_silence_seconds=2.
        self._synthesizer=ThreadPoolExecutor(max_workers=1,thread_name_prefix='tts-synth')
        self._worker=threading.Thread(target=self._run,name='tts-playback',daemon=True)
        self._worker.start()

    @staticmethod
    def _detect_engine(preferred=''):
        if preferred=='piper': return 'piper'
        return Speaker._detect_engine(preferred)

    def apply_config(self,cfg):
        super().apply_config(cfg)
        self.piper_endpoint=(getattr(cfg,'piper_endpoint',self.piper_endpoint) or '').rstrip('/')
        self.piper_length_scale=float(getattr(cfg,'piper_length_scale',self.piper_length_scale))
        self.rvc_enabled=bool(getattr(cfg,'rvc_enabled',self.rvc_enabled))
        self.rvc_endpoint=(getattr(cfg,'rvc_endpoint',self.rvc_endpoint) or '').rstrip('/')

    @property
    def busy(self):
        with self._lock: return self._active or not self._queue.empty() or not self._alerts.empty() or self._resume_job is not None

    def enqueue_alert(self,text='',path=None):
        if not self.enabled:return False
        if path is not None and not Path(path).is_file():return False
        if not text and path is None:return False
        try:self._alerts.put_nowait((self._revision,str(text or '')[:self.max_chars],str(path) if path else None))
        except queue.Full:return False
        self._preempt.set()
        return True

    def enqueue(self,text):
        text=(text or '').strip()
        if not text or not self.available(): return False
        text=text[:self.max_chars]
        with self._lock:
            if self._queue.full():self.last_error='播报队列已满';return False
            revision=self._revision
            future=self._synthesizer.submit(self._synthesize,text,revision)
            try:self._queue.put_nowait((revision,text,None,future));return True
            except queue.Full:
                future.cancel();self.last_error='播报队列已满';return False

    def enqueue_file(self,path):
        path=Path(path)
        if not self.enabled or not path.is_file():return False
        try:
            self._queue.put_nowait((self._revision,'',str(path),None))
            return True
        except queue.Full:
            self.last_error='播报队列已满'
            return False

    def say(self,text):
        if self.interrupt: self.stop()
        return self.enqueue(text)

    def say_all(self,segments,gap=.15):
        if self.interrupt: self.stop()
        return sum(int(self.enqueue(text)) for text in segments)

    def stop(self):
        with self._lock:
            self._revision+=1
            processes=set(self._processes)
            if self._process is not None:processes.add(self._process)
        for process in processes:self._terminate(process)
        self._resume_job=None
        for pending in (self._queue,self._alerts):
            while True:
                try:
                    job=pending.get_nowait()
                    if len(job)==4 and hasattr(job[3],'cancel'):job[3].cancel()
                    pending.task_done()
                except queue.Empty:break
        self._preempt.clear()

    def shutdown(self):
        self._done.set()
        self.stop()
        self._worker.join(timeout=2)
        self._synthesizer.shutdown(wait=False,cancel_futures=True)

    def _execute(self,command,timeout,revision,preemptible=False):
        with self._lock:
            if revision!=self._revision or self._done.is_set(): return False
            self._process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            process=self._process
            self._processes.add(process)
        try:
            deadline=time.monotonic()+timeout
            while True:
                if revision!=self._revision or self._done.is_set():self._terminate(process);return False
                if preemptible and (self._preempt.is_set() or not self._alerts.empty()):
                    self._terminate(process);self._interrupted=True;return False
                try:
                    _,error=process.communicate(timeout=min(.05,max(.001,deadline-time.monotonic())));break
                except subprocess.TimeoutExpired:
                    if time.monotonic()>=deadline:
                        self._terminate(process)
                        raise RuntimeError('音频输出超时，请检查音箱、ALSA 设备及输出路由')
            if revision!=self._revision: return False
            if process.returncode:
                raise RuntimeError(error.decode(errors='replace').strip() or '音频程序退出 '+str(process.returncode))
            return True
        finally:
            with self._lock:
                self._processes.discard(process)
                if self._process is process:self._process=None

    def _run(self):
        while not self._done.is_set():
            if not self._alerts.empty():
                self._play_next_alert();continue
            owner=None
            if self._resume_job is not None:
                revision,text,cached_path,audio=self._resume_job;self._resume_job=None
                future=None
            else:
                try: revision,text,cached_path,future=self._queue.get(timeout=.05);owner=self._queue
                except queue.Empty:continue
                audio=None
            try:
                with self._lock:
                    if revision!=self._revision: continue
                    self._active=True
                if audio is None:
                    if cached_path:audio=Path(cached_path).read_bytes()
                    else:
                        if future is None:future=self._synthesizer.submit(self._synthesize,text,revision)
                        while not future.done() and revision==self._revision and not self._done.is_set():
                            if not self._alerts.empty():self._play_next_alert()
                            else:self._done.wait(.025)
                        if revision!=self._revision or self._done.is_set():continue
                        audio=future.result()
                while not self._alerts.empty() and revision==self._revision:self._play_next_alert()
                if revision!=self._revision:continue
                self._preempt.clear();self._interrupted=False
                if self._play_audio(audio,revision,False):self.spoken+=1;self.last_error=''
                elif self._interrupted and revision==self._revision:
                    # Retain the prepared utterance. After alarms it restarts from
                    # its beginning; no dialogue or queued utterance is discarded.
                    self._resume_job=(revision,text,cached_path,audio)
            except Exception as exc:
                self.failures+=1
                self.last_error=str(exc)
                self._on_log('播报失败：'+self.last_error)
            finally:
                with self._lock:
                    self._process=None
                    self._active=False
                if owner is not None:owner.task_done()

    def _synthesize(self,text,revision):
        with tempfile.TemporaryDirectory(prefix='guard-tts-synth-') as temp:
            path=Path(temp)/'speech.wav'
            voice=self.voice if re.search(r'[\u3400-\u9fff]',text) else 'en-us'
            if self.engine=='piper':
                try:self._piper(path,text,revision)
                except Exception:
                    fallback=shutil.which('espeak-ng') or shutil.which('espeak')
                    if not fallback:raise
                    if not self._execute([fallback,'-v',voice,'-s',str(self.speed),'-a',str(self.volume),'-w',str(path),text],8,revision):return b''
                if self.rvc_enabled:
                    converted=Path(temp)/'converted.wav'
                    try:self._rvc(path,converted,revision);path=converted
                    except Exception as exc:self._on_log('音色转换失败，使用 Piper：'+str(exc))
            elif not self._execute([self.engine,'-v',voice,'-s',str(self.speed),'-a',str(self.volume),'-w',str(path),text],8,revision):return b''
            return path.read_bytes() if revision==self._revision else b''

    def _play_audio(self,audio,revision,alert):
        if not audio or revision!=self._revision:return False
        with self._lock:self._active=True
        device=self.alsa_device or 'plughw:0,0'
        board_output='ascend310b' in device
        if device in ('hw:0,0','plughw:0,0'):
            cards=Path('/proc/asound/cards')
            board_output=bool(cards.is_file() and re.search(r'^\s*0\s+\[ascend310b\s*\]',cards.read_text(),re.M))
        # This board advertises 22050 Hz but its playback pointer does not
        # advance at that rate. Its working physical path is PCM16/48k/mono.
        # Keep USB output formats and the configured voice unchanged.
        if board_output:audio=self._board_pcm(audio)
        with tempfile.TemporaryDirectory(prefix='guard-tts-play-') as temp:
            path=Path(temp)/'audio.wav';path.write_bytes(audio)
            with wave.open(str(path),'rb') as wav:duration=wav.getnframes()/wav.getframerate()
            if not self._route_ready and board_output:
                subprocess.run(['amixer','-c','ascend310b','cset','name=Deviceid','2'],check=True,
                               stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=2)
                self._route_ready=True
            return self._execute(['nice','-n','-10','aplay','-q','-D',device,
                '--buffer-time=100000',str(path)],min(35,duration+2),revision,preemptible=not alert)

    @staticmethod
    def _board_pcm(audio):
        with wave.open(io.BytesIO(audio),'rb') as source:
            channels=source.getnchannels();width=source.getsampwidth();rate=source.getframerate()
            pcm=source.readframes(source.getnframes())
        if channels not in (1,2):raise ValueError('板载扬声器需要单声道或双声道 WAV')
        if width==1:pcm=audioop.bias(pcm,1,-128)
        if width!=2:pcm=audioop.lin2lin(pcm,width,2)
        if channels==2:pcm=audioop.tomono(pcm,2,.5,.5)
        if rate!=48000:pcm,_=audioop.ratecv(pcm,2,1,rate,48000,None)
        out=io.BytesIO()
        with wave.open(out,'wb') as target:
            target.setnchannels(1);target.setsampwidth(2);target.setframerate(48000);target.writeframes(pcm)
        return out.getvalue()

    def _play_next_alert(self):
        wait=self.alert_silence_seconds-(time.monotonic()-self._last_alert_finished)
        if wait>0:self._done.wait(min(wait,.05));return
        try:revision,text,path=self._alerts.get_nowait()
        except queue.Empty:return
        try:
            with self._lock:self._active=True
            if revision!=self._revision:return
            audio=Path(path).read_bytes() if path else self._synthesize(text,revision)
            if self._play_audio(audio,revision,True):self.spoken+=1;self.last_error=''
            self._last_alert_finished=time.monotonic()
        except Exception as exc:
            self.failures+=1;self.last_error=str(exc);self._on_log('告警播报失败：'+str(exc))
        finally:
            self._alerts.task_done()
            if self._alerts.empty():self._preempt.clear()
            with self._lock:self._active=False

    def _piper(self,path,text,revision):
        language='zh' if re.search(r'[\u3400-\u9fff]',text) else 'en'
        payload=json.dumps({'text':text,'language':language,
            'length_scale':self.piper_length_scale,'volume':max(.05,min(1.0,self.volume/100.0))}).encode()
        request=urllib.request.Request(self.piper_endpoint+'/synthesize',data=payload,
            headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(request,timeout=25) as response:
            audio=response.read()
        if revision!=self._revision: return False
        if not audio.startswith(b'RIFF') or len(audio)<1000: raise RuntimeError('Piper 返回的 WAV 无效')
        path.write_bytes(audio)
        return True

    def _rvc(self,source,target,revision):
        request=urllib.request.Request(self.rvc_endpoint+'/convert',data=Path(source).read_bytes(),
            headers={'Content-Type':'audio/wav','X-Index-Rate':'0.65',
                     'X-Output-Gain':str(max(.05,min(1.0,self.volume/100.0)))})
        with urllib.request.urlopen(request,timeout=150) as response:audio=response.read()
        if revision!=self._revision:return False
        if not audio.startswith(b'RIFF') or len(audio)<1000:raise RuntimeError('RVC 返回的 WAV 无效')
        target.write_bytes(audio);return True

    def status(self):
        if self.last_error: return '播报失败：'+self.last_error
        label=('naxida RVC 音色' if self.rvc_enabled else 'Piper 女声') if self.engine=='piper' else super().status()
        return label+('｜播放中' if self.busy else '｜待命')
