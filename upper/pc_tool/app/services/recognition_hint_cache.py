"""Small, single-slot idle prewarmer; never occupies the dialogue synthesizer."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave


class RecognitionHintCache:
    def __init__(self,directory):
        self.directory=Path(directory);self._lock=threading.Lock();self._wake=threading.Event();self._stop=threading.Event()
        self._pending=None;self._inflight=None;self._retry={};self._thread=None;self.error=''

    @staticmethod
    def settings(speaker):
        with speaker._lock:
            return {name:getattr(speaker,name) for name in ('engine','voice','speed','volume','piper_endpoint',
                'piper_length_scale','piper_voice','piper_speaker_id','rvc_enabled','rvc_endpoint')}

    @staticmethod
    def _key(text,settings):
        return hashlib.sha256(json.dumps([text,settings],ensure_ascii=False,sort_keys=True).encode()).hexdigest()

    def ready_or_warm(self,speaker,text,valid):
        settings=self.settings(speaker);key=self._key(text,settings);path=self.directory/(key+'.wav')
        if path.is_file() and path.stat().st_size>1000:return path
        if self._stop.is_set() or not valid():return None
        with self._lock:
            if self._inflight==key or self._pending is not None or time.monotonic()<self._retry.get(key,0.):return None
            self._pending=(key,text,settings,speaker,valid)
            if self._thread is None:
                self._thread=threading.Thread(target=self._run,name='hint-cache',daemon=True);self._thread.start()
            self._wake.set()
        return None

    def _run(self):
        from core.scheduling import set_current_thread_nice
        set_current_thread_nice(9)
        while not self._stop.is_set():
            self._wake.wait(.5);self._wake.clear()
            with self._lock:
                job=self._pending;self._pending=None
                if job is None:continue
                key,text,settings,speaker,valid=job;self._inflight=key
            temporary=None
            try:
                permitted=lambda:not self._stop.is_set() and valid() and self.settings(speaker)==settings
                if not permitted():continue
                audio=self._synthesize(text,settings,permitted)
                if not permitted():continue
                with wave.open(io.BytesIO(audio),'rb') as source:
                    if source.getframerate()<=0 or not 0<source.getnframes()/source.getframerate()<=30:
                        raise ValueError('提示音频时长无效')
                self.directory.mkdir(parents=True,exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.directory,suffix='.part',delete=False) as stream:
                    temporary=Path(stream.name);stream.write(audio)
                if not permitted():continue
                os.replace(temporary,self.directory/(key+'.wav'));temporary=None;self.error=''
            except InterruptedError:
                pass  # Yielding to dialogue is cancellation, not a service fault.
            except Exception as exc:
                self.error='识别提示音频预热失败：'+str(exc)
                with self._lock:
                    self._retry[key]=time.monotonic()+30
                    if len(self._retry)>16:self._retry={key:self._retry[key]}
            finally:
                if temporary is not None:temporary.unlink(missing_ok=True)
                with self._lock:self._inflight=None

    @staticmethod
    def _post(url,payload,headers):
        request=urllib.request.Request(url,data=payload,headers=headers)
        # A disposable prewarm has a much smaller client budget than dialogue.
        # It never enters QueuedSpeaker._synthesizer or its playback subprocess set.
        with urllib.request.urlopen(request,timeout=2.5) as response:audio=response.read(4*1024*1024+1)
        if not audio.startswith(b'RIFF') or not 1000<len(audio)<=4*1024*1024:raise ValueError('提示服务返回的WAV无效')
        return audio

    def _synthesize(self,text,settings,valid):
        if not valid():raise InterruptedError('提示预热已让出')
        if settings['engine']=='piper':
            payload=dict(text=text,language='zh',voice=settings['piper_voice'],speaker_id=settings['piper_speaker_id'],
                length_scale=settings['piper_length_scale'],volume=max(.05,min(1.,settings['volume']/100.)))
            audio=self._post(settings['piper_endpoint'].rstrip('/')+'/synthesize',json.dumps(payload).encode(),{'Content-Type':'application/json'})
            if settings['rvc_enabled']:
                if not valid():raise InterruptedError('提示预热已让出')
                audio=self._post(settings['rvc_endpoint'].rstrip('/')+'/convert',audio,{'Content-Type':'audio/wav',
                    'X-Index-Rate':'0.65','X-Output-Gain':str(max(.05,min(1.,settings['volume']/100.)))})
            return audio
        if settings['engine'] not in ('espeak','espeak-ng'):raise ValueError('提示播报引擎不可用')
        with tempfile.TemporaryDirectory(prefix='guard-hint-') as folder:
            path=Path(folder)/'hint.wav'
            subprocess.run([settings['engine'],'-v',settings['voice'],'-s',str(settings['speed']),'-a',str(settings['volume']),
                '-w',str(path),text],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=2.5)
            return path.read_bytes()

    def close(self):
        self._stop.set();self._wake.set()
        with self._lock:self._pending=None
        if self._thread:self._thread.join(timeout=.3)
