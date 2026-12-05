"""Offline microphone -> multilingual ASR -> streaming vision/chat -> TTS."""
from __future__ import annotations
import audioop
import base64
import json
import os
from pathlib import Path
import queue
import re
import socket
import tempfile
import threading
import time
from datetime import datetime
import urllib.request
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from .conversation_policy import (CONSTRAINT_TEMPLATE, MoodStore, normalize_input,
                                  clean_tts_output, needs_thinking, compact_local_rules,
                                  bounded_local_history, reject_echo)
from .dialog_routing import preferred_backend, may_upgrade_to_api, forbids_cloud, api_thinking_enabled
from .conversation_policy import LOCAL_SYSTEM_PROMPT, MODEL_IDENTITY_REPLY, API_IDENTITY_REPLY, model_identity_question
from .dialog_memory import ConversationMemory


class _RecordedSpeech:
    """Carry wake eligibility alongside the existing fallback WAV recording."""
    def __init__(self,path,decode,wake_at_start=False):
        self.path=path;self.decode=decode;self.wake_at_start=wake_at_start
    def finish(self,cancelled):return '' if cancelled() else self.decode(self.path)
    def close(self):Path(self.path).unlink(missing_ok=True)


class LocalAIClient:
    def __init__(self, config):
        self.config = config
        self.history = []
        self.memory = ConversationMemory(max_rounds=getattr(config.llm,'history_turns',8))
        self.session_route = 'api' if getattr(config.llm,'api_only',False) else 'auto'
        self._api_confirmation_until = 0.0
        # A fresh client never reloads a prior boot's database conversation.
        self.session_id = uuid.uuid4().hex
        self._vosk_models = {}
        self._asr_lock=threading.Lock()
        self.last_metrics={}
        self._network_lock=threading.Lock()
        self._reply_response=None
        self.mood = MoodStore(config.root_dir() / config.llm.mood_path)
        self.mood.value=0  # New GUI/boot = a fresh conversation, including tone.
        self.last_source = 'DeepSeek API' if getattr(config.llm,'api_only',False) else '本地模型'
        self.last_note = ''

    def prepare_asr(self):
        with self._asr_lock:self._prepare_asr()

    def reset_context(self):
        self.history=[];self.memory.reset()
        self.session_route='api' if getattr(self.config.llm,'api_only',False) else 'auto'
        self._api_confirmation_until=0.;self.session_id=uuid.uuid4().hex;self.mood.value=0

    def remember_turn(self,text,answer):
        self.memory.observe_turn(text,answer)
        pair=[{'role':'user','content':text},{'role':'assistant','content':answer}]
        if self.history[-2:]!=pair:self.history=(self.history+pair)[-2*getattr(self.config.llm,'history_turns',8):]

    def conversation_control(self,text):
        """Fixed identity/route/name replies run before model or image routing."""
        value=re.sub(r'[\s，。！？,.!?]','',normalize_input(text)).lower()
        if model_identity_question(text):
            if getattr(self.config.llm,'api_only',False):
                self._api_confirmation_until=0.;return API_IDENTITY_REPLY
            self._api_confirmation_until=time.monotonic()+30.
            return MODEL_IDENTITY_REPLY
        pending=time.monotonic()<self._api_confirmation_until
        self._api_confirmation_until=0.
        if pending and value in ('是','是的','好','好的','可以','切换','切换吧','切换到api','yes','ok'):
            ready,note=self.api_status()
            if not ready:self.last_note=note;return 'API尚未就绪，继续使用当前模式。'
            self.session_route='api';return '已切换到API模式。'
        if pending and value in ('不用','不需要','不要','否','不了','no'):
            return '好的，保持当前回复模式。'
        for route,pattern in (
            ('auto',r'^(?:请)?(?:切回|切换到|切换|恢复|使用)?自动(?:选择|模式|分流)?$'),
            ('local',r'^(?:请)?(?:切回|切换到|切换|改用|只用|使用)本地(?:模型|模式)?$'),
            ('api',r'^(?:请)?(?:切换到|切换|切到|改用|使用)(?:api|deepseek|云端)(?:模型|模式|接入)?$')):
            if re.fullmatch(pattern,value):
                if getattr(self.config.llm,'api_only',False):
                    self.session_route='api'
                    if getattr(self.config.llm,'qwen_preprocess_enabled',False):
                        return '当前对话固定使用DeepSeek API，千问仅作后台辅助。'
                    return '当前已固定使用DeepSeek API，本地大模型已停用。'
                if route=='api' and not self.api_ready():return 'API尚未就绪，继续使用当前模式。'
                self.session_route=route
                return {'auto':'已恢复自动选择回复模式。','local':'已切换到本地模型。','api':'已切换到API模式。'}[route]
        introduced=self.memory.observe_turn(text,'')
        if introduced and self.memory.user_name:return '记住了，你叫%s。'%self.memory.user_name
        if re.search(r'我(?:叫什么|叫啥|的名字(?:是什么|叫什么))',text) and len(text)<80:
            return '你叫%s。'%self.memory.user_name if self.memory.user_name else '这次会话你还没有告诉我名字。'
        return None

    def _prepare_asr(self):
        if self.config.llm.asr_backend!='vosk': return
        import vosk
        vosk.SetLogLevel(-1)
        paths={'zh':self.config.serial.asr_model_dir or 'models/vosk-cn',
               'en':self.config.llm.asr_en_model_dir}
        configured=self.config.llm.asr_language
        languages=('zh','en') if configured=='auto' else (configured,)
        for language in languages:
            value=paths[language]
            path=Path(value)
            if not path.is_absolute(): path=self.config.root_dir()/path
            key=str(path.resolve())
            if language not in self._vosk_models or self._vosk_models[language][0]!=key:
                self._vosk_models[language]=(key,vosk.Model(key))

    def streaming_asr(self,on_partial=None,enhanced_pcm=False):
        from .asr_stream import StreamingVosk
        self.prepare_asr()
        normalize=(lambda pcm:pcm) if enhanced_pcm else self._normalize_pcm16
        return StreamingVosk(self._vosk_models,self.config.llm.asr_language,normalize,on_partial)

    @staticmethod
    def _normalize_pcm16(audio):
        """Raise quiet speech to a useful Vosk level without amplifying near-silence."""
        if not audio:return audio
        rms=audioop.rms(audio,2)
        if rms<50 or rms>=3200:return audio
        return audioop.mul(audio,2,min(6.,3200./rms))

    def _transcribe_vosk(self,path):
        import vosk
        self.prepare_asr()
        with wave.open(str(path),'rb') as stream:
            if stream.getframerate()!=16000 or stream.getnchannels()!=1 or stream.getsampwidth()!=2:
                raise ValueError('识别音频需要 16kHz 单声道 PCM16')
            audio=self._normalize_pcm16(stream.readframes(stream.getnframes()))
        language=self.config.llm.asr_language
        def recognize(lang):
            recognizer=vosk.KaldiRecognizer(self._vosk_models[lang][1],16000)
            recognizer.SetWords(True)
            words=[]
            for offset in range(0,len(audio),8000):
                if recognizer.AcceptWaveform(audio[offset:offset+8000]):
                    words+=json.loads(recognizer.Result()).get('result',[])
            words+=json.loads(recognizer.FinalResult()).get('result',[])
            if words:
                score=sum(item.get('conf',0) for item in words)/len(words)
                text=' '.join(item['word'] for item in words)
                if lang=='zh':text=re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])','',text)
                return score,text
            return None
        languages=['zh','en'] if language=='auto' else [language]
        if len(languages)>1:
            with ThreadPoolExecutor(max_workers=2) as workers:
                candidates=[result for result in workers.map(recognize,languages) if result]
        else:
            result=recognize(languages[0])
            candidates=[result] if result else []
        if not candidates:return ''
        score,text=max(candidates)
        # Wake-word filtering remains the first gate while idle; 0.30 avoids
        # discarding understandable short Chinese phrases from a small model.
        return text if score>=.30 else ''

    def transcribe(self, path):
        if self.config.llm.asr_backend=='vosk': return self._transcribe_vosk(path)
        boundary = 'guard-' + uuid.uuid4().hex
        audio = Path(path).read_bytes()
        parts = []
        for name, value in [('response_format', 'json'), ('language', self.config.llm.asr_language), ('temperature', '0.0')]:
            parts.append(('--'+boundary+'\r\nContent-Disposition: form-data; name="'+name+'"\r\n\r\n'+value+'\r\n').encode())
        parts += [('--'+boundary+'\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\nContent-Type: audio/wav\r\n\r\n').encode(),
                  audio, ('\r\n--'+boundary+'--\r\n').encode()]
        request = urllib.request.Request(self.config.llm.asr_endpoint, data=b''.join(parts),
                    headers={'Content-Type': 'multipart/form-data; boundary='+boundary})
        with urllib.request.urlopen(request, timeout=self.config.llm.timeout) as response:
            data = json.load(response)
        return str(data.get('text', '')).strip()

    def _api_key(self):
        cfg = self.config.llm
        key = os.environ.get(cfg.api_key_env, '').strip() if cfg.api_key_env else ''
        if not key and cfg.api_key_file:
            try: key = self.api_key_path().read_text(encoding='utf-8').strip()
            except OSError: pass
        return key

    def api_key_path(self):
        value=Path(self.config.llm.api_key_file).expanduser()
        return value if value.is_absolute() else self.config.root_dir()/value

    def api_status(self):
        """Return readiness plus an actionable message, never the secret value."""
        cfg=self.config.llm
        if not cfg.api_enabled:
            return False,'DeepSeek API 未启用（设置页把“启用 DeepSeek API”改为 true）'
        if not cfg.api_endpoint.strip():
            return False,'DeepSeek API 地址为空'
        if not cfg.api_model.strip():
            return False,'DeepSeek 模型名为空'
        if not self._api_key():
            if cfg.api_key_file:
                return False,'DeepSeek API 密钥缺失：请写入 '+str(self.api_key_path())
            if cfg.api_key_env:
                return False,'DeepSeek API 密钥缺失：请设置环境变量 '+cfg.api_key_env
            return False,'DeepSeek API 密钥缺失：请配置密钥文件或环境变量'
        return True,'DeepSeek API 已配置（'+cfg.api_model+'）'

    def api_ready(self):
        return self.api_status()[0]

    def cancel_request(self):
        # Interrupt an established streaming read without blocking the UI on
        # HTTPResponse.close()'s buffered-reader lock.
        with self._network_lock:response=self._reply_response
        raw=getattr(getattr(response,'fp',None),'raw',None)
        connection=getattr(raw,'_sock',None)
        if connection is not None:
            try:connection.shutdown(socket.SHUT_RDWR)
            except OSError:pass

    @staticmethod
    def _endpoint(url):
        url = url.strip().rstrip('/')
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('模型地址格式无效')
        if parsed.scheme != 'https' and parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('外部 API 地址需要使用 HTTPS')
        if url.endswith('/chat/completions'): return url
        return url + ('/chat/completions' if url.endswith('/v1') else '/v1/chat/completions')

    def stream(self, text, image=None, on_delta=None, stopped=None, route='auto', context='',
               on_reasoning=None,on_backend=None):
        if stopped and stopped(): return ''
        text = normalize_input(text)
        if not text: raise ValueError('请输入想说的内容')
        if route not in ('auto', 'local', 'api'): raise ValueError('未知对话模式')
        self.last_note=''
        fixed=self.conversation_control(text)
        if not fixed and not image:
            from .dialog_audio import preset_key,load_presets
            key=preset_key(text)
            if key:fixed=load_presets(self.config)[key]
        if fixed:
            self.last_source='本地固定回复';self.last_metrics={'backend':'fixed','first_content_seconds':0.,'reasoning_chars':0}
            self.remember_turn(text,fixed)
            if on_backend:on_backend('fixed')
            if on_delta:on_delta(fixed)
            return fixed
        cfg = self.config.llm
        api_thinking=api_thinking_enabled(cfg,text)
        api_only=bool(getattr(cfg,'api_only',False))
        if api_only:
            if forbids_cloud(text):raise RuntimeError('当前仅启用DeepSeek API；本次要求不上云，因此未发送问题。')
            route='api'
        else:
            if route=='auto' and self.session_route!='auto':route=self.session_route
            if forbids_cloud(text):route='local'
        preferred = preferred_backend(text, route,history_chars=sum(len(m.get('content','')) for m in self.history))
        thinking = preferred == 'api' or needs_thinking(text)
        api_ready,api_note=self.api_status()
        if route=='api' and not api_ready:
            raise RuntimeError(api_note)
        use_api = preferred == 'api' and api_ready
        self.last_note = ''
        self.last_metrics={'reasoning_chars':0,'first_content_seconds':None,'first_reasoning_seconds':None,
                           'upgraded_to_api':False}
        if preferred == 'api' and not use_api: self.last_note = api_note+'；使用本地模型'
        if use_api and image and not cfg.api_allow_images:
            if api_only:raise RuntimeError('当前DeepSeek API未启用画面接入，请改问本地检测状态。')
            use_api = False; self.last_note = '画面使用本地模型，API图片上传未开启'
        self.last_metrics['initial_backend']='api' if use_api else 'local'
        limit = cfg.thinking_max_chars if thinking else cfg.regular_max_chars
        sentences = 3 if thinking else 1
        cloud_system = cfg.system_prompt or ('你是本地语音助手。用用户使用的中文或英文简短回答，一到两句。'
                 '只根据实际提供的画面和状态回答，不编造执行动作。没有图像时不要声称看到了现场。')
        cloud_system += '\n只回答实际知道的内容。收到动作意图不代表动作已执行，必须以控制系统回包为准。'
        if re.search(r'舵机|PWM|脉宽|云台',text,re.I):
            cloud_system += '\n已知设备：普通三线PWM舵机没有角度回传，手动扳动不会改变控制脉宽；只有控制指令会改变输出。控制角度不能当作实测角度。'
        if context: cloud_system += '\n当前设备状态：'+context
        content = text
        if image:
            content = [{'type': 'text', 'text': text},
                       {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,'+image}}]
        final_started=[False]
        def publish(value):
            if value:final_started[0]=True
            if on_delta:on_delta(value)
        def generate(api):
            nonlocal limit,sentences
            if api_only and not api:raise RuntimeError('本地大模型已停用')
            self.last_source = ('思考API' if api_thinking else 'DeepSeek API') if api else '本地模型'
            self.last_metrics['backend']='api' if api else 'local'
            if api:self.last_metrics['api_thinking']=api_thinking
            if on_backend:on_backend('api' if api else 'local')
            if api:
                fast=getattr(cfg,'api_auto_thinking',False) and not api_thinking
                limit,sentences=(cfg.regular_max_chars,2) if fast else (cfg.thinking_max_chars,3)
                if getattr(cfg,'api_auto_thinking',False):
                    rules=('仅输出可直接朗读的连续口语正文，最多%d字%d句。'
                           '直答，不复述问题，不输出思考、Markdown、列表或规则说明。'
                           '情绪基准%d只影响措辞，不对外提及。')%(limit,sentences,self.mood.value)
                else:
                    rules=CONSTRAINT_TEMPLATE.format(mood_val=self.mood.value)
                    rules+='\n本次最多%d字%d句。' % (limit,sentences)
                system=cloud_system+'\n'+rules
                history=bounded_local_history(self.history,getattr(cfg,'history_turns',8),getattr(cfg,'api_history_max_chars',1600))
                token_limit=min(cfg.api_max_tokens,256) if fast else cfg.api_max_tokens
                self.last_metrics['api_system_chars']=len(system)
            else:
                limit=max(1,min(cfg.regular_max_chars,int(getattr(cfg,'local_max_chars',20))))
                sentences=getattr(cfg,'local_max_sentences',2)
                # Preserve the caller's system prompt verbatim; add only the
                # essential runtime facts and one compact speech contract.
                facts='无图不称看见；动作以回包为准。'
                if re.search(r'舵机|PWM|脉宽|云台',text,re.I):
                    facts+='三线舵机无角度回传，手动不改PWM；指令角度非实测。'
                if context:facts+='\n设备回包：'+context
                base=cfg.system_prompt or LOCAL_SYSTEM_PROMPT
                # The new base prompt already includes the common truth rules.
                if '无新鲜画面不称看见' in base:facts=facts.replace('无图不称看见；动作以回包为准。','')
                system=base+'\n'+facts+'\n'+compact_local_rules(self.mood.value,limit,sentences)
                history=bounded_local_history(self.history,getattr(cfg,'local_history_turns',1),
                                               getattr(cfg,'local_history_max_chars',64))
                token_limit=max(1,min(cfg.max_tokens,int(getattr(cfg,'local_max_tokens',32))))
                self.last_metrics['local_history_messages']=len(history)
                self.last_metrics['local_history_chars']=sum(len(item['content']) for item in history)
                self.last_metrics['local_system_chars']=len(system)
                self.last_metrics['local_max_tokens']=token_limit
            session_facts=self.memory.factual_context(text)
            if session_facts:system+='\n'+session_facts
            messages = [{'role':'system','content':system}]+history+[{'role':'user','content':content}]
            payload = dict(model=cfg.api_model if api else cfg.model, messages=messages,
                           stream=True, max_tokens=token_limit)
            headers = {'Content-Type':'application/json', 'Accept':'text/event-stream'}
            if api:
                headers['Authorization'] = 'Bearer ' + self._api_key()
                payload['thinking']={'type':'enabled' if api_thinking else 'disabled'}
                if api_thinking:payload['reasoning_effort']=cfg.api_reasoning_effort
            else:
                local_thinking=bool(getattr(cfg,'local_thinking',True))
                payload['chat_template_kwargs'] = {'enable_thinking':local_thinking}
                payload['reasoning_budget_tokens']=int(getattr(cfg,'local_thinking_budget',32)) if local_thinking else 0
                self.last_metrics['local_thinking']=local_thinking
                self.last_metrics['local_thinking_budget']=payload['reasoning_budget_tokens']
                payload['temperature']=.35
            endpoint = self._endpoint(cfg.api_endpoint if api else (cfg.endpoint or 'http://127.0.0.1:8080/v1/chat/completions'))
            request = urllib.request.Request(endpoint, data=json.dumps(payload).encode(), headers=headers)
            local_timeout=float(getattr(cfg,'local_timeout_seconds',15.0))
            return self._read_reply(request, cfg.api_timeout if api else local_timeout, publish, stopped,
                                    limit,sentences,self.last_metrics,on_reasoning)
        def attempt(api):
            result=generate(api)
            if stopped and stopped():return ''
            if not clean_tts_output(result,limit,sentences):
                raise RuntimeError('模型未返回可朗读内容')
            return result
        try:
            result = attempt(use_api)
        except Exception:
            if stopped and stopped():return ''
            if final_started[0]:
                raise RuntimeError(('DeepSeek' if use_api else '本地模型')+'连接中断，回答尚未完整') from None
            upgrade=may_upgrade_to_api(route,getattr(cfg,'local_fallback_api',True),api_ready,
                                       final_started[0],bool(image),cfg.api_allow_images,forbids_cloud(text))
            if not use_api and upgrade:
                self.last_note='本地模型未完成回复，已转DeepSeek'
                self.last_metrics['upgraded_to_api']=True
                limit,sentences=cfg.thinking_max_chars,3
                try:result=attempt(True)
                except Exception:
                    if stopped and stopped():return ''
                    raise RuntimeError('DeepSeek连接中断，回答尚未完整' if final_started[0]
                                       else '本地与云端模型暂时无法生成回复') from None
            elif use_api and cfg.api_fallback_local and not api_only:
                self.last_note = 'API暂不可用，已改用本地模型'
                try:result = attempt(False)
                except Exception:
                    if stopped and stopped():return ''
                    raise RuntimeError('本地模型连接中断，回答尚未完整' if final_started[0]
                                       else '云端与本地模型暂时无法生成回复') from None
            else:
                raise RuntimeError(('思考API' if use_api else '本地模型') + '暂时无法生成回复') from None
        if stopped and stopped(): return ''
        answer = clean_tts_output(result, limit, sentences)
        if not answer: raise RuntimeError('模型未返回可朗读内容')
        if reject_echo(answer,text):
            answer='我在呢，今天也可以一起聊聊。' if re.search(r'你好|在吗|hello|hi\b',text,re.I) else '这次没能给出有效回答，请换个说法。'
            self.last_note=(self.last_note+'；' if self.last_note else '')+'模型复述已拦截，使用简短兜底'
        self.remember_turn(text,answer)
        return answer

    def _read_reply(self,request, timeout, on_delta, stopped, limit, sentences,metrics=None,on_reasoning=None):
        result = ''
        metrics=metrics if metrics is not None else {}
        started=time.monotonic();finish_reason=None
        with urllib.request.urlopen(request,timeout=timeout) as response:
            with self._network_lock:self._reply_response=response
            if 'text/event-stream' not in response.headers.get('Content-Type',''):
                data=json.load(response)
                if data.get('error'): raise RuntimeError('模型接口拒绝请求')
                choices=data.get('choices') or []
                message=((choices[0] if choices else {}).get('message') or {})
                text=str(message.get('content') or '')
                if text and on_delta:on_delta(clean_tts_output(text,limit,sentences))
                return text
            for line in response:
                if stopped and stopped():
                    return ''
                if time.monotonic()-started>timeout:
                    raise TimeoutError('模型回复超过本轮时限')
                if not line.startswith(b'data:'): continue
                raw=line[5:].strip()
                if raw==b'[DONE]': break
                item=json.loads(raw)
                if item.get('error'): raise RuntimeError('模型接口拒绝请求')
                choices=item.get('choices') or []
                choice=choices[0] if choices else {}
                fields=choice.get('delta') or {}
                finish_reason=choice.get('finish_reason') or finish_reason
                reasoning=fields.get('reasoning_content') or ''
                if reasoning:
                    if metrics.get('first_reasoning_seconds') is None:metrics['first_reasoning_seconds']=round(time.monotonic()-started,3)
                    metrics['reasoning_chars']=metrics.get('reasoning_chars',0)+len(reasoning)
                    if on_reasoning:on_reasoning()  # State only; raw reasoning is never spoken or persisted.
                delta=fields.get('content') or ''
                if delta:
                    if metrics.get('first_content_seconds') is None:metrics['first_content_seconds']=round(time.monotonic()-started,3)
                    result+=delta
                    shown=clean_tts_output(result, limit, sentences)
                    if on_delta: on_delta(shown)
                    # Finish once the spoken answer is complete, rather than
                    # generating tokens which the speech contract would discard.
                    # The display cleaner may shorten a clause and add a dot.
                    # Only the model's actual sentence boundary can end work.
                    completed=len(re.findall(r'[。！？!?]|(?<!\d)\.(?=\s|$)',result))
                    if completed>=sentences or (completed and len(result)>=limit):break
                    if len(result)>8192: raise RuntimeError('模型输出超过限制')
        if not result.strip():
            if finish_reason=='length':raise RuntimeError('思考token预算用尽，未返回最终回答')
            raise RuntimeError('模型未返回最终回答')
        return result.strip()


class ConversationService:
    def __init__(self, app):
        self.app=app
        self.client=LocalAIClient(app.config)
        from .qwen_preprocess import QwenPreprocessor
        self.preprocessor=QwenPreprocessor(app.config)
        self.business=None
        self._lock=threading.RLock()
        self._jobs=queue.Queue(maxsize=1)
        self._stop=threading.Event()
        self._listen=False
        self._thread=None
        self._vad_thread=None
        self._revision=0
        self.reply_route='api' if getattr(app.config.llm,'api_only',False) else 'auto'
        from .dialog_audio import DialogAudioCache
        speaker=getattr(app,'tts',None)
        self.voice_cache=DialogAudioCache(app.config,speaker) if speaker is not None else None
        self._awake_until=0.0
        self._wake_hold=False
        self._state=dict(stage='待命',heard='',answer='',error='',latency=0.0,listening=False,
                         source='DeepSeek API' if getattr(app.config.llm,'api_only',False) else '本地模型',route_note='',mood_val=self.client.mood.value)

    def snapshot(self):
        with self._lock:
            required=bool(self.app.config.llm.require_wake_word)
            remaining=max(0.,self._awake_until-time.monotonic())
            return dict(self._state,reply_route=self.reply_route,session_id=self.client.session_id,
                        context_turns=len(self.client.history)//2,
                        qwen_preprocess=self.preprocessor.snapshot(),
                        api_only=bool(getattr(self.app.config.llm,'api_only',False)),
                        wake_required=required,awake=not required or self._wake_hold or remaining>0,
                        wake_remaining_seconds=round(remaining,1),wake_holding=self._wake_hold,
                        local_thinking=bool(getattr(self.app.config.llm,'local_thinking',True)))

    def _open_wake_window(self,now=None):
        with self._lock:
            self._awake_until=(time.monotonic() if now is None else now)+float(self.app.config.llm.wake_window_seconds)
            self._wake_hold=True

    def _close_wake_window(self):
        with self._lock:self._awake_until=0.;self._wake_hold=False

    def _refresh_wake_window(self,stage,busy,now):
        # Count idle time after a reply, never charge API/TTS time to the user.
        with self._lock:
            active=self._wake_hold or now<self._awake_until
            if not active:return
            if self._wake_hold and (busy or stage not in ('待命','错误') or self._jobs.unfinished_tasks):
                self._awake_until=now+float(self.app.config.llm.wake_window_seconds)
            elif self._wake_hold:
                self._awake_until=now+float(self.app.config.llm.wake_window_seconds)
                self._wake_hold=False
            elif busy:
                self._awake_until=now+float(self.app.config.llm.wake_window_seconds)

    def set_reply_route(self,route):
        if route not in ('auto','local','api'):raise ValueError('未知对话模式')
        if getattr(self.app.config.llm,'api_only',False):route='api'
        self.reply_route=route;self.client.session_route=route;self.client._api_confirmation_until=0.

    def reset_context(self):
        self.cancel();self.client.reset_context();self.reply_route=self.client.session_route
        self._close_wake_window()
        source='DeepSeek API' if getattr(self.app.config.llm,'api_only',False) else '本地模型'
        self.client.last_metrics={}
        if self.business is not None:self.business.reset()
        self.update(heard='',answer='',heard_partial='',error='',source=source,route_note='本次会话上下文已清空',
                    mood_val=self.client.mood.value,latency=0.,first_text_seconds=0.,first_sentence_seconds=0.,asr_seconds=0.,business_details={})

    def update(self, **values):
        with self._lock: self._state.update(values)

    def start(self,warm_presets=True):
        if self._thread and self._thread.is_alive(): return
        self._stop.clear()
        # Publish the heavy stage before starting the worker so the startup
        # coordinator cannot mistake the previous "待命" state for completion.
        self.update(stage='准备语音模型')
        self._thread=threading.Thread(target=self._work,name='local-dialog',daemon=True)
        self._thread.start()
        from .tts_local import QueuedSpeaker
        if warm_presets and self.voice_cache is not None and isinstance(self.app.tts,QueuedSpeaker):
            threading.Thread(target=self.voice_cache.warm,args=(self._stop.is_set,),
                             name='dialog-presets',daemon=True).start()
        self._vad_thread=threading.Thread(target=self._vad,name='dialog-vad',daemon=True)
        self._vad_thread.start()

    def listen(self, enabled,activate=False):
        self._listen=bool(enabled and self.app.config.llm.enabled)
        error=''
        if self._listen:
            try:
                if not self.app.start_audio():
                    self._listen=False;error='麦克风启动失败，请检查设备并重新开始监听'
            except Exception as exc:
                self._listen=False;error='麦克风启动失败：'+str(exc)
        self.update(listening=self._listen)
        if not self._listen:self._close_wake_window()
        if error:self.update(error=error)
        if self._listen and activate:
            self._open_wake_window()
            self.update(source='已唤醒',route_note='请直接提问；对话窗口结束后说“你好小杨”再次唤醒。')
            if self.app.config.tts.enabled and self.voice_cache is not None:self.voice_cache.enqueue('wake_zh')
        return self._listen if enabled else True

    def cancel(self):
        with self._lock: self._revision+=1
        self.client._api_confirmation_until=0.
        self.client.cancel_request()
        self.app.tts.stop()
        while True:
            try:
                _,audio,_,_,_=self._jobs.get_nowait()
                self._discard_audio(audio)
                self._jobs.task_done()
            except queue.Empty: break
        self.update(stage='待命')

    @staticmethod
    def _discard_audio(audio):
        if audio is None:return
        if hasattr(audio,'finish') and hasattr(audio,'close'):audio.close()
        else:Path(audio).unlink(missing_ok=True)

    def stop(self):
        self._stop.set()
        self.preprocessor.stop()
        self._listen=False
        self.cancel()
        for thread in (self._vad_thread,self._thread):
            if thread and thread.is_alive(): thread.join(timeout=1)

    def submit(self, text='', audio=None, with_image=False, route=None):
        if not self.app.config.llm.enabled:
            self._discard_audio(audio)
            self.update(error='本地对话已关闭')
            return False
        try:
            route=self.reply_route if route is None else route
            text=normalize_input(text)
            if route not in ('auto','local','api'): raise ValueError('未知对话模式')
            if not text and not audio: raise ValueError('请输入文字或录制语音')
        except ValueError as exc:
            self._discard_audio(audio)
            self.update(error=str(exc)); return False
        # Single pending request; never queue an unbounded conversation backlog.
        try:
            self._jobs.put_nowait((text,audio,with_image,self._revision,route))
            return True
        except queue.Full:
            if audio:
                self._discard_audio(audio)
            self.update(error='已有待处理的问题，请等待回复或点击停止回复后重试')
            return False

    def _complete(self, text, answer, started, source, note='', thinking=False,spoken_prefix='',preset=None):
        cfg=self.app.config.llm
        if answer not in (MODEL_IDENTITY_REPLY,API_IDENTITY_REPLY):
            answer=clean_tts_output(answer, cfg.thinking_max_chars if thinking else cfg.regular_max_chars,
                                    3 if thinking else getattr(cfg,'local_max_sentences',2))
        if not answer: raise RuntimeError('没有生成可朗读内容')
        visible=time.monotonic()-started
        self.update(heard=text,answer=answer)
        if not self.snapshot().get('first_text_seconds'):
            self.update(first_text_seconds=round(visible,3))
        # Start synthesis/playback before SQLite history and mood persistence.
        # Those writes are not needed to speak the answer and may wait on a DB lock.
        remaining=answer[len(spoken_prefix):].strip() if spoken_prefix and answer.startswith(spoken_prefix) else answer
        if self.app.config.tts.enabled and remaining:
            accepted=(self.voice_cache.enqueue(preset) if preset and self.voice_cache is not None
                      else self.app.tts.enqueue(remaining))
            if accepted and not self.snapshot().get('first_sentence_seconds'):
                self.update(first_sentence_seconds=round(time.monotonic()-started,3))
        self.client.remember_turn(text,answer)
        self.app.data.record_dialog('user',text)
        self.app.data.record_dialog('assistant',answer)
        warning=''
        try: self.client.mood.complete_turn(text)
        except OSError: warning='回复已生成，情绪状态保存失败'
        self.update(heard=text,answer=answer,stage='待命',source=source,route_note=note,
                    mood_val=self.client.mood.value,error=warning,
                    latency=round(time.monotonic()-started,2))

    def record_once(self, seconds=5):
        if self.snapshot()['stage'] not in ('待命','错误'):
            self.update(error='对话正在处理，请先停止回复或等待完成再录音');return False
        try:
            if not self.app.start_audio():
                self.update(stage='错误',error='麦克风启动失败，未开始录音');return False
        except Exception as exc:
            self.update(stage='错误',error='麦克风启动失败：'+str(exc));return False
        revision=self._revision
        self.update(stage='录音中',error='')
        def capture():
            if self._stop.wait(seconds) or revision!=self._revision: return
            path=self.app.audio.save_last(seconds,self.app.config.root_dir()/'logs/dialog-tmp')
            if not path or not self.submit(audio=path):
                self.update(stage='错误',error='没有录到有效音频，或对话服务忙')
        threading.Thread(target=capture,name='dialog-record-once',daemon=True).start()
        return True

    def _image(self):
        import cv2
        frame,age=self.app.camera.latest_with_age()
        if frame is None or age>1.5: raise RuntimeError('没有可用的新鲜摄像头画面')
        height,width=frame.shape[:2]
        scale=min(1,384/max(height,width))
        if scale<1: frame=cv2.resize(frame,(round(width*scale),round(height*scale)))
        ok,encoded=cv2.imencode('.jpg',frame,[cv2.IMWRITE_JPEG_QUALITY,75])
        if not ok: raise RuntimeError('画面编码失败')
        return base64.b64encode(encoded).decode()

    @staticmethod
    def _query_days(text):
        if re.search(r"\b(today|today's)\b|今天", text, re.I):
            return 1
        match = re.search(r"(?:最近|近|过去)\s*([一二两三四五六七八九十两\d]+)\s*天", text)
        if not match:
            match = re.search(r"(?:last|past)\s+(\d+)\s+days?", text, re.I)
        if not match and re.search(r"(?:最近|近|过去)?\s*(?:一|1)\s*(?:周|星期)|(?:last|past)\s+week",text,re.I):
            return 7
        if not match and re.search(r"(?:最近|近|过去)?\s*(?:一个月|1个月)|(?:last|past)\s+month",text,re.I):
            return 30
        if not match:
            return 3
        raw = match.group(1)
        digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                  "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        return max(1, int(raw) if raw.isdigit() else digits.get(raw, 3))

    def _wake(self,text,started_awake=False):
        """Return (accepted, remaining text); typed UI requests bypass this method."""
        separator=r'[，,。.!！?？\s]*'
        phrases=[item.strip() for item in self.app.config.llm.wake_phrases.split(',') if item.strip()]
        # Only tolerate homophones of a configured wake phrase. Configuring
        # "你好小杨" must not silently leave the old "小阳在吗" trigger active.
        if '你好小杨' in phrases:phrases.extend(('你好小羊','你好小阳','你好小洋','你好小扬'))
        if '小杨在没' in phrases:phrases.extend(('小羊在没','小阳在吗'))
        alternatives=[]
        for phrase in phrases:
            clean=re.sub(r'[，,。.!！?？\s]','',phrase)
            alternatives.append(separator.join(re.escape(char) for char in clean))
        pattern=r'^\s*(?:'+('|'.join(alternatives))+r')'+separator
        match=re.match(pattern,text,re.I)
        now=time.monotonic()
        if match:
            self._open_wake_window(now)
            return True,text[match.end():].strip()
        if not getattr(self.app.config.llm,'require_wake_word',True):return True,text.strip()
        with self._lock:
            if started_awake or self._wake_hold or now<self._awake_until:
                self._open_wake_window(now)
                return True,text.strip()
        return False,''

    def _security_answer(self, text):
        wants_strangers = bool(re.search(r"陌生人|strangers?", text, re.I))
        wants_suspicious = bool(re.search(r"可疑(?:人员|人)?|suspects?|suspicious", text, re.I))
        if not (wants_strangers or wants_suspicious):
            return ""
        days = self._query_days(text)
        stats = self.app.data.security_stats(days)
        if re.search(r"[\u3400-\u9fff]", text):
            parts = []
            if wants_strangers:
                part = "确认陌生人%d人，相关记录%d次" % (
                    stats["stranger_people"], stats["stranger_events"])
                if stats["unmerged_events"]:
                    part += "（其中%d次尚未归并到具体人员）" % stats["unmerged_events"]
                parts.append(part)
            if wants_suspicious:
                parts.append("明确标记的可疑人员%d人，相关记录%d次" % (
                    stats["suspicious_people"], stats["suspicious_events"]))
            prefix="近%d天" % stats['days']
            if stats.get('requested_days',days)>stats.get('retention_days',30):
                prefix="只保留近%d天记录，按%d天" % (stats['retention_days'],stats['days'])
            answer = "%s：%s。陌生人不会自动算作可疑人员。" % (prefix, "；".join(parts))
        else:
            parts = []
            if wants_strangers:
                parts.append("%d confirmed strangers in %d related records" % (
                    stats["stranger_people"], stats["stranger_events"]))
            if wants_suspicious:
                parts.append("%d explicitly marked suspicious people in %d records" % (
                    stats["suspicious_people"], stats["suspicious_events"]))
            shown=stats['days']
            prefix="Last %d days" % shown
            if stats.get('requested_days',days)>stats.get('retention_days',30):
                prefix="Only %d days are retained; using %d days" % (stats['retention_days'],shown)
            answer = "%s: %s. Strangers are not automatically classified as suspicious." % (
                prefix, "; ".join(parts))
        if stats.get("truncated"):
            answer += " 记录超过查询上限，结果可能不完整。" if re.search(r"[\u3400-\u9fff]", text) else " The event query limit was reached."
        return answer

    def _voice_demo_answer(self, text):
        """Handle the five spoken demo intents with current database values."""
        if getattr(self.app.config.llm,'business_tools_enabled',False):
            from .business_queries import BusinessQueries,NeedsClarification
            try:
                query=BusinessQueries(self.app.data.store.path,getattr(getattr(self.app,'attendance',None),'repository',None))
                request=query.parse(text)
                return query.query(request)['summary'] if request else ''
            except NeedsClarification as exc:return str(exc)
        from .backend_summary import voice_demo_summary, SummaryUnavailable
        value = re.sub(r'[\s，。！？,!?、]', '', text).lower()
        intent = None
        person = ''
        if re.search(r'今天.*(?:刷脸|通行|进门)|(?:刷脸|通行|进门).*今天', value) and re.search(r'多少|几人|几次|总量|总数|共|一共有', value):
            intent = 'passage'
        elif re.search(r'陌生人', value) and re.search(r'多少|几人|几个|几位|有没有|抓拍', value):
            intent = 'strangers_today'
        elif re.search(r'异常|告警|报警', value) and re.search(r'今天|今日|现在|目前|有无|有没有|什么|东西', value):
            intent = 'alerts_today'
        elif re.search(r'没到|未到|还没到|还未到|没来|未进门', value) and re.search(r'多少|几人|几位|还有|目前|现在', value):
            intent = 'not_arrived'
        elif re.search(r'今早|今天早上|早上', value) and re.search(r'来过|进门|到过|刷脸', value):
            found = re.search(r'(.{1,20}?)(?:今早|今天早上|早上)', text)
            person = (found.group(1) if found else '').strip(' ，,？?')
            person = re.sub(r'^(?:帮我|请|查一下|查查|看看)+', '', person).strip()
            if person:
                intent = 'person_morning'
        if not intent:
            return ''
        try:
            result = voice_demo_summary(self.app.data.store.path, intent, person)
        except (SummaryUnavailable, OSError, ValueError, KeyError, TypeError):
            return '数据库暂时无法读取，不能把读取失败当作零人，请稍后再问。'
        if intent == 'passage':
            return '已查询数据库，今日住户通行共%d人次，全部核验通过。' % result['count']
        if intent == 'strangers_today':
            return '今日共抓拍%d位陌生人，已过滤重复数据，照片与生图提示词均已存档。' % result['count']
        if intent == 'person_morning':
            if not result['event_time']:
                return '查询记录中，今早没有找到%s的刷脸通行记录。' % person
            try:clock=datetime.fromisoformat(result['event_time'].replace('Z','+00:00')).strftime('%H:%M')
            except ValueError:clock=result['event_time']
            return '查询到今早%s刷脸进入，通行记录已入库。' % clock
        if intent == 'alerts_today':
            return ('今日无异常告警，云台巡航与门禁识别均运行正常。' if not result['count']
                    else '今日共记录%d条异常告警，请查看告警列表核实。' % result['count'])
        return '在册人员共%d位，目前还有%d位未产生今日通行记录。' % (result['total'], result['not_arrived'])

    def _backend_answer(self,text):
        from .backend_summary import query_intent,period_args,answer_summary,SummaryUnavailable
        intent=query_intent(text,getattr(self,'_last_backend_intent',None))
        if intent is None:
            self._last_backend_intent=None
            return ''
        self._last_backend_intent=intent
        data=getattr(self.app,'data',None)
        reader=getattr(data,'backend_summary',None)
        if not callable(reader):return '当前无法读取实时数据库，不能确认人数或记录数量。'
        try:return answer_summary(intent,reader(**period_args(text)))
        except (SummaryUnavailable,OSError,ValueError,KeyError,TypeError):
            return '数据库暂时无法读取，不能把读取失败当作零人，请稍后再问。'

    def _attendance_answer(self,text):
        service=getattr(self.app,'attendance',None)
        if service is None:return ''
        try:
            if not hasattr(self,'_attendance_dialog'):
                from .attendance_dialog import AttendanceDialog
                self._attendance_dialog=AttendanceDialog(service.repository,
                    lambda result:self.update(export_path=result['path']))
            return self._attendance_dialog.answer(text)
        except (OSError,ValueError,TypeError) as exc:
            return '考勤查询或导出未完成：'+str(exc)
        except Exception:
            return '考勤数据库暂时无法读取，未确认导出成功，请稍后重试。'

    def _thinking_prompt(self):
        path=self.app.config.root_dir()/self.app.config.tts.thinking_audio_path
        cache=getattr(self,'voice_cache',None)
        if cache is not None and ('data/voice/alerts/class_-1.wav' in str(path).replace('\\','/')
                                  or not self.app.config.tts.thinking_audio_path):
            return cache.enqueue('thinking_zh')
        if not self.app.tts.enqueue_file(path):
            if cache is not None:return cache.enqueue('thinking_zh')
            return self.app.tts.enqueue('收到，我想一下。')

    def _device_context(self, text):
        if not re.search(r'舵机|PWM|脉宽|电压|云台|串口',text,re.I):return ''
        control=getattr(self.app,'control',None)
        if control is None:return '没有本轮设备实时回包，不能编造读数。'
        state=control.snapshot().get('gimbal') or {}
        if not state.get('healthy'):return '当前未收到有效设备回包，不能编造PWM、电压或运动结果。'
        return json.dumps({k:state.get(k) for k in ('pan_us','tilt_us','battery_mv','open_loop')},ensure_ascii=False)

    def _servo_answer(self, text):
        """Answer hardware facts/readings from known capabilities, never invented measurements."""
        if re.search(r'手动|扳动|用手',text) and re.search(r'PWM|脉宽|读数|参数',text,re.I):
            return '三线舵机不回传实际角度，手动转动不会改变控制脉宽，只有控制指令会改变它。'
        if not re.search(r'PWM|脉宽|舵机|云台|电压',text,re.I):return ''
        if re.search(r'设置|调到|改成|改为|旋转|转到',text):return ''
        if not re.search(r'多少|参数|读数|信号值|查看|显示|读取|电压',text):return ''
        control=getattr(self.app,'control',None)
        state=(control.snapshot().get('gimbal') or {}) if control is not None else {}
        if not state.get('healthy') or state.get('pan_us') is None or state.get('tilt_us') is None:
            return '当前没有有效的C30D回包，暂时读不到舵机脉宽和电压。'
        answer='底座%d微秒，俯仰%d微秒' % (state['pan_us'],state['tilt_us'])
        if state.get('battery_mv') is not None:answer+='，电池%.2f伏' % (state['battery_mv']/1000.)
        return answer+'。'

    def _detection_answer(self,text):
        """Answer simple runtime-status questions from local state, not a model."""
        if not re.search(r'检测|识别|摄像头|安全模块|人脸模块',text,re.I):return ''
        if not re.search(r'状态|正常|运行|开启|启动|有没有工作|是否工作|怎么样',text,re.I):return ''
        camera=getattr(getattr(self.app,'camera',None),'stats',lambda:{})()
        vision=getattr(getattr(self.app,'vision',None),'status',lambda:{})()
        safety=getattr(getattr(self.app,'safety',None),'status',lambda:{'stage':'disabled'})()
        parts=[]
        parts.append('摄像头'+('在线' if camera.get('state')=='online' else '未在线'))
        if vision.get('analyzer'):
            parts.append('人脸检测运行中，约%.1f赫兹'%float(vision.get('detect_fps',0.)))
        elif vision.get('ready'):
            parts.append('人脸模型已加载但分析线程未运行')
        else:parts.append('人脸模型尚未就绪')
        stage=str(safety.get('stage','disabled'))
        labels={'ready':'安全检测运行中','paused':'安全检测因负载暂停','starting':'安全检测正在启动',
                'loading':'安全检测正在加载模型','disabled':'安全检测未启用','degraded':'安全检测已降级',
                'failed':'安全检测启动失败'}
        parts.append(labels.get(stage,'安全检测状态为'+stage))
        return '；'.join(parts)+'。'

    def _work(self):
        try:
            self.update(stage='准备语音模型')
            self.client.prepare_asr()
            self.update(stage='待命')
        except Exception as exc:
            self.update(stage='错误',error='语音模型加载失败：'+str(exc))
        while not self._stop.is_set():
            try: text,audio,with_image,revision,route=self._jobs.get(timeout=.2)
            except queue.Empty: continue
            started=time.monotonic()
            cancelled=lambda revision=revision: self._stop.is_set() or revision!=self._revision
            chunks=None;ack_timer=None;reply_visible=threading.Event();reply_finished=threading.Event()
            ack_lock=threading.Lock()
            try:
                if cancelled(): continue
                self.client.last_metrics={}
                self.update(stage='语音识别' if audio else '生成回复',error='',answer='',heard_partial='',
                            first_text_seconds=0.,first_sentence_seconds=0.,asr_seconds=0.)
                if audio:
                    asr_started=time.monotonic()
                    text=audio.finish(cancelled) if hasattr(audio,'finish') else self.client.transcribe(audio)
                    self.update(asr_seconds=round(time.monotonic()-asr_started,3))
                    if cancelled():continue
                    if not text or text.strip() in ('谢谢观看','感谢观看','Thank you.','you','嗯','啊','呃','哦'):
                        self.update(stage='待命'); continue
                    accepted,text_after_wake=self._wake(text,started_awake=getattr(audio,'wake_at_start',False) is True)
                    if not accepted:
                        self.update(heard=text,answer='',stage='待命',source='等待唤醒',
                            route_note='请说“你好小杨”，或点“开始语音对话”后直接提问。'); continue
                    if not text_after_wake:
                        self._complete(text,'我在呢，请说。',started,'本地唤醒',preset='wake_zh')
                        continue
                    text=text_after_wake
                if cancelled(): continue
                text=normalize_input(text)
                self.update(heard=text,stage='读取画面' if with_image else '生成回复',route_note='',business_details={})
                self.client.last_note=''
                fixed=self.client.conversation_control(text)
                if fixed is not None:
                    self.reply_route=self.client.session_route
                    self.client.last_metrics={'backend':'fixed','first_content_seconds':0.,'reasoning_chars':0}
                    self._complete(text,fixed,started,'本地固定回复',self.client.last_note)
                    continue
                api_only=bool(getattr(self.app.config.llm,'api_only',False))
                if forbids_cloud(text):route='local'
                elif api_only:route='api'
                from .dialog_audio import preset_key,SpeechChunks
                key=preset_key(text) if not with_image else None
                if key:
                    from .dialog_audio import load_presets
                    self.client.last_metrics={'backend':'fixed','preset':key,'first_content_seconds':0.,'reasoning_chars':0}
                    phrase=self.voice_cache.phrase(key) if self.voice_cache is not None else load_presets(self.app.config)[key]
                    self._complete(text,phrase,started,'本地预设',preset=key)
                    if key=='bye_zh':self._close_wake_window()
                    continue
                if getattr(self.app.config.llm,'business_tools_enabled',False) and not with_image:
                    if self.business is None:
                        from .business_dialog import BusinessDialog
                        self.business=BusinessDialog(self.app,self.client,self.preprocessor)
                    def business_delta(value):
                        if not cancelled() and value:
                            self.update(answer=value,first_text_seconds=round(time.monotonic()-started,3))
                    outcome=self.business.handle(text,cancelled,business_delta)
                    if cancelled():continue
                    if outcome is not None:
                        self.client.last_metrics=outcome.get('metrics',{'backend':'data'})
                        self.update(business_details=outcome.get('details',{}))
                        if outcome.get('export_path'):self.update(export_path=outcome['export_path'])
                        self._complete(text,outcome['answer'],started,outcome.get('source','本地业务数据'),thinking=True)
                        continue
                direct_answer=self._voice_demo_answer(text) if not getattr(self.app.config.llm,'business_tools_enabled',False) else ''
                direct_source='本地实时数据'
                if not direct_answer:
                    direct_answer=self._attendance_answer(text);direct_source='本地考勤数据'
                if not direct_answer:
                    direct_answer=self._backend_answer(text);direct_source='本地实时数据'
                if not direct_answer:
                    direct_answer=self._security_answer(text);direct_source='本地记录'
                if not direct_answer:
                    direct_answer=self._servo_answer(text);direct_source='本地设备信息'
                if not direct_answer:
                    direct_answer=self._detection_answer(text);direct_source='本地检测状态'
                if direct_answer:
                    if cancelled():continue
                    self.client.last_metrics={'backend':'data','data_source':direct_source,
                        'first_content_seconds':round(time.monotonic()-started,3),'reasoning_chars':0}
                    self._complete(text,direct_answer,started,direct_source,thinking=direct_source in ('本地记录','本地实时数据','本地考勤数据'))
                    continue
                if api_only and forbids_cloud(text):
                    self._complete(text,'当前只启用DeepSeek API，这次要求不上云，因此未发送问题。',started,'接口状态')
                    continue
                if api_only and with_image and not self.app.config.llm.api_allow_images:
                    self._complete(text,'当前API未开启画面接入，可以询问本地检测状态。',started,'接口状态')
                    continue
                use_image=with_image if api_only else (with_image or bool(re.search(r'看看|画面|摄像头|镜头|你看到|看到了|look|camera|what.*see|image',text,re.I)))
                image=self._image() if use_image else None
                chunks=SpeechChunks(lambda part:self.app.config.tts.enabled and self.app.tts.enqueue(part))
                def delta(answer):
                    if cancelled(): return
                    if answer:
                        with ack_lock:reply_visible.set()
                    self.update(answer=answer,stage='生成回复',source=self.client.last_source,route_note=self.client.last_note)
                    if answer and not self.snapshot().get('first_text_seconds'):
                        self.update(first_text_seconds=round(time.monotonic()-started,3))
                    before=chunks.spoken
                    if not reject_echo(answer,text):chunks.feed(answer)
                    if not before and chunks.spoken:self.update(first_sentence_seconds=round(time.monotonic()-started,3))
                explicit_api = route == 'api'
                preferred = preferred_backend(text,route)
                api_ready,api_note = self.client.api_status()
                if explicit_api and not api_ready:
                    self._complete(text,'DeepSeek暂未接通，请检查网络与API配置。',started,'接口状态',api_note)
                    continue
                use_api=(preferred=='api' and api_ready
                         and (not image or self.app.config.llm.api_allow_images))
                stream_route='api' if use_api else route
                acknowledged=[False]
                def backend(value):
                    nonlocal ack_timer
                    if cancelled():return
                    if value=='api':
                        deliberate=api_thinking_enabled(self.app.config.llm,text)
                        if not acknowledged[0] and self.app.config.tts.enabled:
                            acknowledged[0]=True
                            if not getattr(self.app.config.llm,'api_auto_thinking',False):
                                self._thinking_prompt()
                            elif deliberate:
                                # Fast answers must not wait behind a filler.
                                # Bind this job's cancellation state before the next loop iteration.
                                def acknowledge(visible=reply_visible,finished=reply_finished,
                                                guard=cancelled,lock=ack_lock):
                                    with lock:
                                        if not visible.is_set() and not finished.is_set() and not guard() and not self.app.tts.busy:
                                            self._thinking_prompt()
                                ack_timer=threading.Timer(2.5,acknowledge);ack_timer.daemon=True;ack_timer.start()
                        self.update(stage='思考中（DeepSeek）' if deliberate else '快速回答（DeepSeek）',source='DeepSeek')
                    else:self.update(stage='生成回复（本地）',source='本地模型')
                def reasoning():
                    if not cancelled():
                        stage='思考中（DeepSeek）' if self.client.last_metrics.get('backend')=='api' else '本地思考中'
                        self.update(stage=stage)
                backend('api' if use_api else 'local')
                answer=self.client.stream(text,image,delta,cancelled,route=stream_route,
                                          context=self._device_context(text),on_reasoning=reasoning,
                                          on_backend=backend)
                if cancelled(): continue
                reply_finished.set()
                cloud_answer=self.client.last_metrics.get('backend')=='api' or self.client.last_source in ('思考API','DeepSeek API')
                self._complete(text,answer,started,self.client.last_source,
                               self.client.last_note or (api_note if cloud_answer else ''),
                               thinking=cloud_answer or needs_thinking(text),spoken_prefix=chunks.spoken)
            except Exception as exc:
                if not cancelled():
                    self.update(stage='错误',error=str(exc))
                    self.app.log('本地对话失败：'+str(exc))
                    if chunks is not None and chunks.spoken and self.app.config.tts.enabled:
                        self.app.tts.enqueue('刚才连接中断，这次回答还没说完。')
            finally:
                reply_finished.set()
                if ack_timer is not None:ack_timer.cancel()
                self._discard_audio(audio)
                self._jobs.task_done()

    def _vad(self):
        onset=None
        last_voice=0.0
        active=0
        last_finish=0.0
        noise=[]
        session=None;cursor=None;last_sequence=None;capture_awake=False
        while not self._stop.wait(.05):
            stage=self.snapshot()['stage']
            busy=self.app.tts.busy
            self._refresh_wake_window(stage,busy,time.monotonic())
            if not self._listen or busy or stage not in ('待命','错误','收听中'):
                if session is not None:session.close();session=None
                onset=None; active=0; last_finish=time.monotonic()
                continue
            level=self.app.audio_level()
            db=float(level.get('dbfs',-90))
            now=time.monotonic()
            if not self.app.audio.running or (level.get('updated_at') and now-level['updated_at']>.6):
                if session is not None:session.close();session=None
                onset=None;active=0
                if stage=='收听中':self.update(stage='待命',heard_partial='')
                continue
            if now-last_finish<.2:continue
            sequence=level.get('sequence')
            fresh=sequence is None or sequence!=last_sequence
            if fresh:last_sequence=sequence
            if fresh and onset is None and active==0:
                noise=(noise+[db])[-40:]
            if not noise: noise=[db]
            floor=sorted(noise)[max(0,len(noise)//5)]
            base=self.app.config.llm.vad_threshold_dbfs
            threshold=max(base,min(-18,floor+7)) if len(noise)>=10 else base
            voice_active=(bool(level['voice_active']) and float(level.get('enhanced_dbfs',db))>base
                          if 'voice_active' in level else db>threshold)
            if fresh and voice_active:
                active+=1
                if active>=2:
                    if onset is None:
                        onset=now-.2
                        with self._lock:
                            capture_awake=self._wake_hold or now<self._awake_until
                        self.update(stage='收听中',heard_partial='')
                        if (self.app.config.llm.stream_asr and self.app.config.llm.asr_backend=='vosk'
                                and hasattr(self.app.audio,'pcm_since')):
                            try:
                                revision=self._revision
                                def partial(value,revision=revision):
                                    if revision==self._revision and self.snapshot()['stage']=='收听中':
                                        self.update(heard_partial=value)
                                enhanced=getattr(self.app.audio,'provides_asr_pcm',False)
                                if enhanced:
                                    session=self.client.streaming_asr(partial,enhanced_pcm=True)
                                else:session=self.client.streaming_asr(partial)
                                # Keep word beginnings, but exclude the just-finished TTS tail.
                                pre_roll=min(.6,max(.1,now-last_finish-.02))
                                cursor,frames,_=self.app.audio.pcm_since(pre_roll=pre_roll)
                                for _,pcm in frames:session.feed(pcm)
                            except Exception:
                                if session is not None:session.close()
                                session=None
                    last_voice=now
            elif fresh and onset is None: active=0
            if session is not None:
                cursor,frames,gap=self.app.audio.pcm_since(cursor)
                if gap:session.fail('麦克风音频已过期，请重新说一遍')
                for _,pcm in frames:session.feed(pcm)
            if onset is not None and (now-last_voice>=self.app.config.llm.vad_silence_ms/1000 or now-onset>=9):
                seconds=min(10,now-onset+.3)
                if last_voice-onset>=.25:
                    if session is not None:
                        session.wake_at_start=capture_awake
                        session.end();audio=session;session=None
                    else:
                        directory=self.app.config.root_dir()/'logs'/'dialog-tmp'
                        audio=self.app.audio.save_last(seconds,directory)
                        if audio:audio=_RecordedSpeech(audio,self.client.transcribe,capture_awake)
                    if audio:
                        self.update(stage='语音识别',heard_partial='')
                        if not self.submit(audio=audio):self.update(stage='待命')
                    else:self.update(stage='待命')
                else:
                    if session is not None:session.close();session=None
                    self.update(stage='待命',heard_partial='')
                onset=None; active=0; last_finish=now
        if session is not None:session.close()
