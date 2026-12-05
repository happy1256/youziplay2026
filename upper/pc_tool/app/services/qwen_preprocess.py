"""Bounded, asynchronous local intent hints; never SQL, facts or a routing authority."""
from collections import OrderedDict
import json,queue,subprocess,threading,time,urllib.request
from urllib.parse import urlparse


class QwenPreprocessor:
    LABELS={'B':'业务查询候选','C':'普通对话','U':'不明确'}
    def __init__(self,config):
        self.config=config;self._jobs=queue.Queue(maxsize=1);self._stop=threading.Event()
        self._lock=threading.Lock();self._cache=OrderedDict();self._state={'stage':'未启用','label':'','seconds':0.}
        self._response=None;self._worker=None
    def snapshot(self):
        with self._lock:return dict(self._state)
    def _update(self,**kw):
        with self._lock:self._state.update(kw)
    def start(self):
        if not getattr(self.config.llm,'qwen_preprocess_enabled',False):return
        if self._worker and self._worker.is_alive():return
        self._worker=threading.Thread(target=self._run,name='qwen-business-hints',daemon=True);self._worker.start()
    def submit(self,text):
        text=str(text).strip()[:300]
        with self._lock:
            if text in self._cache:
                self._cache.move_to_end(text);return dict(self._cache[text],cached=True)
        if self._stop.is_set() or not getattr(self.config.llm,'qwen_preprocess_enabled',False):return None
        self.start()
        try:self._jobs.put_nowait(text)
        except queue.Full:pass
        return None
    def hint(self,text):
        with self._lock:return dict(self._cache.get(str(text).strip()[:300],{}))
    def stop(self):
        self._stop.set()
        with self._lock:response=self._response
        sock=getattr(getattr(getattr(response,'fp',None),'raw',None),'_sock',None)
        if sock is not None:
            try:sock.shutdown(2)
            except OSError:pass
    def _classify(self,text,timeout=5):
        endpoint=getattr(self.config.llm,'qwen_preprocess_endpoint','http://127.0.0.1:8081').rstrip('/')
        parsed=urlparse(endpoint)
        if parsed.hostname not in ('127.0.0.1','localhost','::1') or parsed.scheme!='http':raise ValueError('千问预处理只允许本机地址')
        payload={'model':'guard-qwen-intent','messages':[{'role':'system','content':
            '判断本机业务查询B或闲聊C。查考勤、人员来过、陌生人、异常告警、识别记录为B；聊天、常识、问候为C。无法判断为U。只输出字母。'},
            {'role':'user','content':text}],'stream':False,'temperature':0,'max_tokens':4,
            'chat_template_kwargs':{'enable_thinking':False},'grammar':'root ::= "B" | "C" | "U"'}
        req=urllib.request.Request(endpoint+'/v1/chat/completions',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
        began=time.monotonic()
        with urllib.request.urlopen(req,timeout=timeout) as response:
            with self._lock:self._response=response
            try:data=json.loads(response.read(32769))
            finally:
                with self._lock:self._response=None
        label=str(data['choices'][0]['message']['content']).strip()
        if label not in self.LABELS:raise ValueError('千问意图输出无效')
        return {'label':label,'description':self.LABELS[label],'seconds':round(time.monotonic()-began,3),'cached':False,'advisory_only':True}
    def _run(self):
        try:
            self._update(stage='启动中')
            subprocess.run(['systemctl','start','duojianbaoweishi-qwen-preprocess.service'],capture_output=True,timeout=20,check=True)
            # Prime the stable prompt on this low-priority worker, outside reply latency.
            try:self._classify('你好',timeout=15)
            except Exception:pass
            self._update(stage='就绪')
        except Exception:
            self._update(stage='未就绪，查询正常继续')
        while not self._stop.is_set():
            try:text=self._jobs.get(timeout=.2)
            except queue.Empty:continue
            try:
                self._update(stage='后台预处理')
                result=self._classify(text)
                if self._stop.is_set():continue
                with self._lock:
                    self._cache[text]=result;self._cache.move_to_end(text)
                    while len(self._cache)>64:self._cache.popitem(last=False)
                self._update(stage='就绪',**result)
            except Exception:self._update(stage='超时或不可用，查询正常继续')
            finally:self._jobs.task_done()
