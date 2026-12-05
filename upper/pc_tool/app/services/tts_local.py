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
import hashlib
from collections import OrderedDict
from concurrent.futures import Future,ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from app.services.tts import Speaker


class QueuedSpeaker(Speaker):
    def __init__(self,*args,**kwargs):
        cache_entries=kwargs.pop('audio_cache_entries',64)
        cache_bytes=kwargs.pop('audio_cache_bytes',16*1024*1024)
        if type(cache_entries) is not int or not 0<=cache_entries<=256:
            raise ValueError('invalid audio cache entry limit')
        if type(cache_bytes) is not int or not 0<=cache_bytes<=64*1024*1024:
            raise ValueError('invalid audio cache byte limit')
        self.piper_endpoint=(kwargs.pop('piper_endpoint','http://127.0.0.1:8179') or '').rstrip('/')
        self.piper_length_scale=float(kwargs.pop('piper_length_scale',1.25))
        self.piper_voice=str(kwargs.pop('piper_voice','auto') or 'auto').strip() or 'auto'
        self.piper_speaker_id=int(kwargs.pop('piper_speaker_id',0))
        self.rvc_enabled=bool(kwargs.pop('rvc_enabled',False))
        self.rvc_endpoint=(kwargs.pop('rvc_endpoint','http://127.0.0.1:8180') or '').rstrip('/')
        super().__init__(*args,**kwargs)
        # Configuration updates and cache enqueue checks share the same short
        # lock; callbacks can safely call enqueue while holding a snapshot.
        self._lock=threading.RLock()
        self._queue=queue.Queue(maxsize=8)
        self._done=threading.Event()
        self._revision=0
        self._active=False
        self._advisory_active=False
        self._active_advisory=None
        self._advisory_generation=0
        self._route_ready=False
        self._alerts=queue.Queue(maxsize=8)
        self._preempt=threading.Event()
        self._resume_job=None
        self._interrupted=False
        self._last_alert_finished=-1e9
        self._processes=set()
        # Repeated data replies and committed streaming clauses share the
        # same bounded, memory-only WAV cache. No extra ALSA handle is opened.
        self._audio_cache=OrderedDict();self._audio_cache_bytes=0
        self._cache_max_entries=cache_entries;self._cache_max_bytes=cache_bytes
        self._cache_max_item_bytes=min(cache_bytes,2*1024*1024)
        self._cache_hits=0;self._cache_misses=0
        self._synthesis_lock=threading.Lock()
        self._warm_future=None;self._warm_key=None
        self.alert_silence_seconds=2.
        self._synthesizer=ThreadPoolExecutor(max_workers=1,thread_name_prefix='tts-synth')
        self._worker=threading.Thread(target=self._run,name='tts-playback',daemon=True)
        self._worker.start()

    @staticmethod
    def _detect_engine(preferred=''):
        if preferred=='piper': return 'piper'
        return Speaker._detect_engine(preferred)

    def apply_config(self,cfg):
        with self._lock:
            before=self._config_key()
            super().apply_config(cfg)
            self.piper_endpoint=(getattr(cfg,'piper_endpoint',self.piper_endpoint) or '').rstrip('/')
            self.piper_length_scale=float(getattr(cfg,'piper_length_scale',self.piper_length_scale))
            self.piper_voice=str(getattr(cfg,'piper_voice',self.piper_voice) or 'auto').strip() or 'auto'
            self.piper_speaker_id=int(getattr(cfg,'piper_speaker_id',self.piper_speaker_id))
            self.rvc_enabled=bool(getattr(cfg,'rvc_enabled',self.rvc_enabled))
            self.rvc_endpoint=(getattr(cfg,'rvc_endpoint',self.rvc_endpoint) or '').rstrip('/')
            processes=self._cancel_locked() if before!=self._config_key() else ()
            if processes or before!=self._config_key():self.last_error=''
        # No network request or prewarming happens during configuration.
        for process in processes:self._terminate(process)

    def _config_key(self):
        return tuple(getattr(self,name) for name in ('enabled','engine','requested_engine',
            'voice','speed','volume','alsa_device','max_chars','interrupt','piper_endpoint',
            'piper_length_scale','piper_voice','piper_speaker_id','rvc_enabled','rvc_endpoint'))

    def _audio_key(self,text):
        values=[text,self._config_key()]
        return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode('utf-8')).hexdigest()

    @staticmethod
    def _valid_cached_wav(audio):
        if not isinstance(audio,bytes) or len(audio)<1000:return False
        try:
            with wave.open(io.BytesIO(audio),'rb') as stream:
                channels=stream.getnchannels();width=stream.getsampwidth();frames=stream.getnframes()
                if channels not in (1,2) or width not in (1,2,3,4) or not 8000<=stream.getframerate()<=192000:
                    return False
                if stream.getcomptype()!='NONE' or frames<=0:return False
                return len(stream.readframes(frames))==frames*channels*width
        except (ValueError,TypeError,EOFError,wave.Error):return False

    def _cached_audio_locked(self,key):
        audio=self._audio_cache.get(key)
        if audio is None:return None
        if not self._valid_cached_wav(audio):
            self._audio_cache.pop(key,None)
            self._audio_cache_bytes=sum(len(item) for item in self._audio_cache.values() if isinstance(item,bytes))
            return None
        self._audio_cache.move_to_end(key);self._cache_hits+=1
        return audio

    def _cache_audio_locked(self,key,audio):
        if (not isinstance(audio,bytes) or not self._cache_max_entries or not self._cache_max_bytes
                or len(audio)>self._cache_max_item_bytes or not self._valid_cached_wav(audio)):
            return
        previous=self._audio_cache.pop(key,None)
        if previous is not None:self._audio_cache_bytes-=len(previous)
        self._audio_cache[key]=audio;self._audio_cache_bytes+=len(audio)
        while len(self._audio_cache)>self._cache_max_entries or self._audio_cache_bytes>self._cache_max_bytes:
            _,old=self._audio_cache.popitem(last=False);self._audio_cache_bytes-=len(old)

    def cache_status(self):
        with self._lock:
            return {'entries':len(self._audio_cache),'bytes':self._audio_cache_bytes,
                    'max_entries':self._cache_max_entries,'max_bytes':self._cache_max_bytes,
                    'hits':self._cache_hits,'misses':self._cache_misses}

    def warm_current_voice(self,stopped=lambda:False):
        """Schedule one silent, idle-only warmup on the existing synthesizer.

        Return a Future yielding True for a successful current-voice warmup,
        or None when busy/already warm. Configuration callbacks never call HTTP.
        """
        with self._lock:
            if self._done.is_set() or stopped() or not self.available() or self.engine!='piper' or self.busy:return None
            key=self._config_key();revision=self._revision
            if self._warm_key==key:return None
            if self._warm_future is not None and not self._warm_future.done():return None
            def warm():
                # A question queued after scheduling gets priority if warmup
                # has not started its request yet. Never enqueue audible audio.
                with self._lock:
                    if revision!=self._revision or self._done.is_set() or stopped() or self.busy:return False
                with self._synthesis_lock:
                    with self._lock:
                        if revision!=self._revision or stopped() or self.busy:return False
                    text='我在呢，请说。'
                    audio,cacheable=self._render_uncached(text,revision)
                    with self._lock:
                        if revision!=self._revision or self._done.is_set() or stopped() or self._config_key()!=key:return False
                        if cacheable and self._valid_cached_wav(audio):
                            self._cache_audio_locked(self._audio_key(text),audio);self._warm_key=key;return True
                        return False
            self._warm_future=self._synthesizer.submit(warm)
            return self._warm_future

    @property
    def busy(self):
        with self._lock: return self._active or not self._queue.empty() or not self._alerts.empty() or self._resume_job is not None

    def enqueue_alert(self,text='',path=None):
        if path is not None and not Path(path).is_file():return False
        if not text and path is None:return False
        with self._lock:
            if not self.enabled:return False
            self._cancel_advisories_locked()
            try:self._alerts.put_nowait((self._revision,str(text or '')[:self.max_chars],str(path) if path else None))
            except queue.Full:return False
            self._preempt.set()
            return True

    def enqueue(self,text):
        text=(text or '').strip()
        if not text or not self.available(): return False
        text=text[:self.max_chars]
        with self._lock:
            if not self.available():return False
            if self._queue.full():self.last_error='播报队列已满';return False
            self._cancel_advisories_locked()
            revision=self._revision
            cached=self._cached_audio_locked(self._audio_key(text))
            if cached is not None:
                # A completed cache hit must not wait behind an old cancelled
                # HTTP synthesis or a silent warmup on the one executor.
                future=Future();future.set_result(cached)
            else:future=self._synthesizer.submit(self._synthesize,text,revision)
            try:self._queue.put_nowait((revision,text,None,future));return True
            except queue.Full:
                future.cancel();self.last_error='播报队列已满';return False

    def enqueue_advisory(self,text,valid,path=None):
        """Only a cached WAV may enter this idle-only, disposable playback slot."""
        if path is None or not Path(path).is_file():return False
        with self._lock:
            if self.busy or not self.available() or not valid():return False
            revision=self._revision
            token=SimpleNamespace(advisory_guard=valid,generation=self._advisory_generation)
            # Clear only old idle state, under the same lock used to publish a
            # new formal request. Playback must never clear later cancellation.
            self._preempt.clear()
            self._queue.put_nowait((revision,text[:self.max_chars],str(path),token));return True

    def _advisory_valid(self,token):
        try:return token is not None and token.generation==self._advisory_generation and bool(token.advisory_guard())
        except Exception:return False

    def _cancel_advisories_locked(self):
        self._advisory_generation+=1
        if self._advisory_active:self._preempt.set()

    def cancel_advisory(self):
        with self._lock:
            self._cancel_advisories_locked()

    def enqueue_file(self,path):
        path=Path(path)
        if not path.is_file():return False
        with self._lock:
            if not self.enabled:return False
            self._cancel_advisories_locked()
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
            processes=self._cancel_locked()
        for process in processes:self._terminate(process)

    def _cancel_locked(self):
        self._revision+=1
        self._cancel_advisories_locked()
        if self._warm_future is not None:self._warm_future.cancel()
        processes=set(self._processes)
        if self._process is not None:processes.add(self._process)
        self._resume_job=None
        for pending in (self._queue,self._alerts):
            while True:
                try:
                    job=pending.get_nowait()
                    if len(job)==4 and hasattr(job[3],'cancel'):job[3].cancel()
                    pending.task_done()
                except queue.Empty:break
        self._preempt.clear()
        return processes

    def shutdown(self):
        self._done.set()
        self.stop()
        self._worker.join(timeout=2)
        self._synthesizer.shutdown(wait=False,cancel_futures=True)

    def _execute(self,command,timeout,revision,preemptible=False):
        with self._lock:
            if revision!=self._revision or self._done.is_set(): return False
            advisory=self._active_advisory if preemptible else None
            if advisory is not None and not self._advisory_valid(advisory):return False
            self._process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            process=self._process
            self._processes.add(process)
        try:
            deadline=time.monotonic()+timeout
            while True:
                if revision!=self._revision or self._done.is_set():self._terminate(process);return False
                if preemptible and (self._preempt.is_set() or not self._alerts.empty() or
                                    (advisory is not None and not self._advisory_valid(advisory))):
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
            with self._lock:
                resumed=self._resume_job
                self._resume_job=None
            if resumed is not None:
                revision,text,cached_path,audio=resumed
                future=None
            else:
                try: revision,text,cached_path,future=self._queue.get(timeout=.05);owner=self._queue
                except queue.Empty:continue
                audio=None
            advisory=future if getattr(future,'advisory_guard',None) else None
            try:
                with self._lock:
                    if revision!=self._revision: continue
                    if advisory and (not self._advisory_valid(advisory) or not self._queue.empty()):continue
                    self._active=True
                    self._advisory_active=advisory is not None
                    self._active_advisory=advisory
                if audio is None:
                    if cached_path:audio=Path(cached_path).read_bytes()
                    else:
                        if future is None:future=self._synthesizer.submit(self._synthesize,text,revision)
                        while not future.done() and revision==self._revision and not self._done.is_set():
                            if advisory and (not self._advisory_valid(advisory) or not self._queue.empty() or not self._alerts.empty()):break
                            if not self._alerts.empty():self._play_next_alert()
                            else:self._done.wait(.025)
                        if revision!=self._revision or self._done.is_set():continue
                        if advisory and (not self._advisory_valid(advisory) or not self._queue.empty() or not self._alerts.empty()):
                            future.cancel();continue
                        audio=future.result()
                if advisory and (not self._advisory_valid(advisory) or not self._queue.empty() or not self._alerts.empty()):continue
                while not self._alerts.empty() and revision==self._revision:self._play_next_alert()
                if revision!=self._revision:continue
                with self._lock:
                    if advisory and not self._advisory_valid(advisory):continue
                    if advisory is None:self._preempt.clear()
                    self._interrupted=False
                if self._play_audio(audio,revision,False):self.spoken+=1;self.last_error=''
                elif self._interrupted and revision==self._revision and not advisory:
                    # Retain the prepared utterance. After alarms it restarts from
                    # its beginning; no dialogue or queued utterance is discarded.
                    with self._lock:
                        if revision==self._revision:self._resume_job=(revision,text,cached_path,audio)
            except Exception as exc:
                self.failures+=1
                self.last_error=str(exc)
                self._on_log('播报失败：'+self.last_error)
            finally:
                with self._lock:
                    self._process=None
                    self._active=False
                    self._advisory_active=False
                    self._active_advisory=None
                if owner is not None:owner.task_done()

    def _synthesize(self,text,revision):
        with self._lock:
            if revision!=self._revision or self._done.is_set():return b''
            key=self._audio_key(text);audio=self._cached_audio_locked(key)
            if audio is not None:return audio
        # Preset prewarming and uncached alerts can enter from other existing
        # workers. Serialize a miss and recheck so one text is rendered once.
        with self._synthesis_lock:
            with self._lock:
                if revision!=self._revision or self._done.is_set():return b''
                key=self._audio_key(text);audio=self._cached_audio_locked(key)
                if audio is not None:return audio
                self._cache_misses+=1
            audio,cacheable=self._render_uncached(text,revision)
            with self._lock:
                if revision!=self._revision or self._done.is_set() or self._audio_key(text)!=key:return b''
                # Temporary Piper/RVC fallback audio is never retained as the
                # selected voice, so recovery is tried again on the next turn.
                if cacheable:
                    self._cache_audio_locked(key,audio)
                    if self.engine=='piper' and self._valid_cached_wav(audio):self._warm_key=self._config_key()
            return audio

    def _render_uncached(self,text,revision):
        with self._lock:
            if revision!=self._revision or self._done.is_set():return b'',False
            engine=self.engine;speed=self.speed;volume=self.volume;rvc_enabled=self.rvc_enabled
            piper_voice=self.piper_voice
            voice=('cmn' if engine=='piper' else self.voice) if re.search(r'[\u3400-\u9fff]',text) else 'en-us'
        cacheable=True
        with tempfile.TemporaryDirectory(prefix='guard-tts-synth-') as temp:
            path=Path(temp)/'speech.wav'
            if engine=='piper':
                try:
                    if not self._piper(path,text,revision):return b'',False
                except Exception:
                    if revision!=self._revision:return b'',False
                    if piper_voice!='auto':raise
                    cacheable=False
                    fallback=shutil.which('espeak-ng') or shutil.which('espeak')
                    if not fallback:raise
                    if not self._execute([fallback,'-v',voice,'-s',str(speed),'-a',str(volume),'-w',str(path),text],8,revision):return b'',False
                if rvc_enabled:
                    converted=Path(temp)/'converted.wav'
                    try:
                        if not self._rvc(path,converted,revision):return b'',False
                        path=converted
                    except Exception as exc:
                        cacheable=False;self._on_log('音色转换失败，使用 Piper：'+str(exc))
            elif not self._execute([engine,'-v',voice,'-s',str(speed),'-a',str(volume),'-w',str(path),text],8,revision):return b'',False
            return (path.read_bytes(),cacheable) if revision==self._revision else (b'',False)

    def _play_audio(self,audio,revision,alert):
        with self._lock:
            if not audio or revision!=self._revision:return False
            self._active=True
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
        with self._lock:
            if revision!=self._revision or self._done.is_set():return False
            endpoint=self.piper_endpoint
            payload=json.dumps({'text':text,'language':language,'voice':self.piper_voice,
                'speaker_id':self.piper_speaker_id,'length_scale':self.piper_length_scale,
                'volume':max(.05,min(1.0,self.volume/100.0))}).encode()
        request=urllib.request.Request(endpoint+'/synthesize',data=payload,
            headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(request,timeout=25) as response:
            audio=response.read()
        if revision!=self._revision: return False
        if not audio.startswith(b'RIFF') or len(audio)<1000: raise RuntimeError('Piper 返回的 WAV 无效')
        path.write_bytes(audio)
        return True

    def _rvc(self,source,target,revision):
        with self._lock:
            if revision!=self._revision or self._done.is_set():return False
            endpoint=self.rvc_endpoint;volume=self.volume
        request=urllib.request.Request(endpoint+'/convert',data=Path(source).read_bytes(),
            headers={'Content-Type':'audio/wav','X-Index-Rate':'0.65',
                     'X-Output-Gain':str(max(.05,min(1.0,volume/100.0)))})
        with urllib.request.urlopen(request,timeout=150) as response:audio=response.read()
        if revision!=self._revision:return False
        if not audio.startswith(b'RIFF') or len(audio)<1000:raise RuntimeError('RVC 返回的 WAV 无效')
        target.write_bytes(audio);return True

    def voice_catalog(self):
        """GET /voices; call from a worker, never a Tk callback.

        Returns {'voices': [{id, name, language, speakers:[{id, name}]}],
        'default_voices': {'zh': voice_id, 'en': voice_id}}. A legacy list response
        is wrapped in that dictionary. Network/schema failures are raised.
        """
        with self._lock:endpoint=self.piper_endpoint
        request=urllib.request.Request(endpoint+'/voices',method='GET')
        with urllib.request.urlopen(request,timeout=5) as response:
            result=json.loads(response.read().decode('utf-8'))
        if isinstance(result,list):result={'voices':result,'default_voices':{}}
        if (not isinstance(result,dict) or not isinstance(result.get('voices'),list)
                or not isinstance(result.get('default_voices',{}),dict)):
            raise ValueError('Piper 音色目录格式无效')
        if any(not isinstance(voice,dict) or not isinstance(voice.get('id'),str)
               or not isinstance(voice.get('speakers',[]),list) for voice in result['voices']):
            raise ValueError('Piper 音色目录条目无效')
        return {'voices':result['voices'],'default_voices':result.get('default_voices',{})}

    def status(self):
        if not self.enabled:return super().status()
        if self.last_error: return '播报失败：'+self.last_error
        label=('Piper '+self.piper_voice+' / speaker '+str(self.piper_speaker_id)
               +(' + naxida RVC' if self.rvc_enabled else '')) if self.engine=='piper' else super().status()
        return label+('｜播放中' if self.busy else '｜待命')
