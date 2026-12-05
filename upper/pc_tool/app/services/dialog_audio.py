"""Small fixed replies cached in the existing configured voice; no playback channel."""
import hashlib,json,re,threading
from contextlib import nullcontext
from pathlib import Path
from .conversation_policy import clean_tts_output

DEFAULT_PRESETS={
    'thinking_zh':'收到，我想一下。','thinking_en':'Got it. Let me think.',
    'wake_zh':'我在呢，请说。','hello_zh':'你好，我在。','hello_en':'Hello, I am here.',
    'thanks_zh':'不客气，有需要随时叫我。','bye_zh':'好的，有需要再叫我。',
    'identity_zh':'我是小杨，可以陪你聊天，也能协助安保巡查。'}

def preset_key(text):
    value=re.sub(r'[\s，。！？,.!?、]','',text).lower()
    if value in ('你好','您好','嗨','在吗','小杨在吗'):return 'hello_zh'
    if value in ('hi','hello','hey'):return 'hello_en'
    if value in ('谢谢','谢谢你','谢谢小杨','多谢','辛苦了'):return 'thanks_zh'
    if value in ('再见','拜拜','先这样','不聊了'):return 'bye_zh'
    if value in ('你是谁','你叫什么','你叫什么名字','你的名字是什么'):return 'identity_zh'
    return None


def load_presets(config):
    """Use the existing user-authored phrases in both text and voice paths."""
    phrases=dict(DEFAULT_PRESETS)
    source=config.root_dir()/getattr(config.llm,'preset_file','dialog_presets.json')
    if source.is_file():
        try:
            values=json.loads(source.read_text(encoding='utf-8'))
            if isinstance(values,dict):
                for key,value in values.items():
                    if key in phrases and isinstance(value,str) and 0<len(value.strip())<=80:
                        phrases[key]=value.strip()
        except (OSError,ValueError):pass
    return {key:clean_tts_output(value,config.llm.regular_max_chars,
        3 if key.startswith('thinking_') else 1) for key,value in phrases.items()}


class DialogAudioCache:
    def __init__(self,config,speaker):
        self.config=config;self.speaker=speaker;self._lock=threading.Lock()
        self.directory=config.root_dir()/'data/voice/dialogue'
        self.reload()

    def reload(self):
        self.phrases=load_presets(self.config)

    def phrase(self,key):self.reload();return self.phrases[key]

    def path(self,key):
        speaker=self.speaker
        fingerprint=[self.phrases[key]]+[getattr(speaker,name,None) for name in
            ('engine','voice','speed','volume','piper_endpoint','piper_length_scale',
             'piper_voice','piper_speaker_id','rvc_enabled','rvc_endpoint')]
        sha=hashlib.sha256(json.dumps(fingerprint,ensure_ascii=False).encode()).hexdigest()[:24]
        return self.directory/(key+'-'+sha+'.wav')

    def cached(self,key):
        path=self.path(key)
        return path if path.is_file() and path.stat().st_size>1000 else None

    def enqueue(self,key):
        self.reload()
        # Guard cache lookup and enqueue with the speaker's configuration lock.
        # QueuedSpeaker uses RLock, so a voice change cannot slip between them.
        with getattr(self.speaker,'_lock',nullcontext()):
            path=self.cached(key)
            if path is not None and self.speaker.enqueue_file(path):return True
            return bool(self.speaker.enqueue(self.phrases[key]))

    def ensure(self,key):
        self.reload()
        with getattr(self.speaker,'_lock',nullcontext()):
            path=self.path(key)
            if self.cached(key):return path
            revision=self.speaker._revision
            phrase=self.phrases[key]
        # Rendering uses the SAME voice pipeline, including optional RVC.
        audio=self.speaker._synthesize(phrase,revision)
        if revision!=self.speaker._revision or self.path(key)!=path:
            raise RuntimeError('音色或语速已切换，本次旧配置预热已取消')
        if not audio.startswith(b'RIFF') or len(audio)<1000:raise RuntimeError('预设语音合成无效')
        self.directory.mkdir(parents=True,exist_ok=True)
        with self._lock:
            temp=path.with_suffix('.tmp');temp.write_bytes(audio);temp.replace(path)
        return path

    def warm(self,stopped=lambda:False):
        # A persisted phrase cache does not warm a newly restarted Piper
        # process. Warm the selected live voice once, not eight phrases/voices
        # ahead of the first real question. All output stays on the one speaker.
        import time
        while self.speaker.busy and not stopped():time.sleep(.05)
        if stopped():return
        revision=self.speaker._revision
        warm=getattr(self.speaker,'warm_current_voice',None)
        if callable(warm):
            try:
                future=warm(stopped=stopped)
                if future is None:return
                while not future.done():
                    if stopped():future.cancel();return
                    time.sleep(.05)
                if not future.result():return
            except Exception:return
        if stopped() or self.speaker._revision!=revision or self.speaker.busy:return
        # In normal operation this copies the just-warmed, memory-cached WAV
        # into the existing small preset cache without another model request.
        try:self.ensure('wake_zh')
        except Exception:pass


class SpeechChunks:
    """Commit only accepted, stable punctuation-delimited prefixes once."""
    def __init__(self,enqueue):self.enqueue=enqueue;self.spoken=''
    def feed(self,text,final=False):
        if self.spoken and not text.startswith(self.spoken):return
        rest=text[len(self.spoken):]
        while rest:
            match=re.match(r'^(.+?[。！!?]|.+?\.(?:\s|$))',rest)
            if not match:
                match=re.match(r'^(.{12,}?[，,；;：:])',rest)
            if match:part=match.group(0)
            elif final:part=rest
            else:break
            if not self.enqueue(part.strip()):break
            self.spoken+=part;rest=text[len(self.spoken):]
