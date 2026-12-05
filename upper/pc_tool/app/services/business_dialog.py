"""Conversation/session bridge for typed business tools and optional local hints."""
import re,time
from .business_queries import BusinessQueries,NeedsClarification
from .business_tools import BusinessToolAssistant,export_authorized,is_business_question


class BusinessDialog:
    def __init__(self,app,client,preprocessor=None):
        self.app=app;self.client=client;self.preprocessor=preprocessor;self.previous=None;self.previous_at=0.
        repo=getattr(getattr(app,'attendance',None),'repository',None)
        self.queries=BusinessQueries(app.data.store.path,repo,
            retention_days=getattr(app.config.storage,'retention_days',30))
        self.tools=BusinessToolAssistant(client,self.queries.query)
    def reset(self):self.previous=None;self.previous_at=0.
    def _remember(self,result):
        request=result.get('request')
        if request and result.get('status') in ('ok','no_data'):
            self.previous=dict(request);self.previous_at=time.monotonic()
        elif result.get('status') in ('needs_clarification','error'):
            # A failed new question must not leave an older roster eligible
            # for an ambiguous "把名单导出来" follow-up.
            self.reset()
    def _finish(self,text,outcome,parse_ms):
        details=outcome.setdefault('details',{})
        results=outcome.get('results') or ([details] if details.get('evidence') else [])
        metrics=outcome.setdefault('metrics',{});metrics['route_parse_ms']=round(parse_ms,2)
        route=('DeepSeek工具查询（%d次）'%metrics.get('tool_calls',0)) if metrics.get('tool_calls') else str(outcome.get('source','本地查询'))
        evidence=[]
        for result in results:
            if isinstance(result.get('evidence'),dict):
                item=dict(result['evidence'],question=text,route=route)
                evidence.append(item)
        if not evidence:
            evidence=[{'question':text,'route':route,'status':details.get('status','needs_clarification'),
                'summary':outcome.get('answer',''),'conditions':{},'counts':{},'export':{'ready':False,'path':''}}]
        details['query_evidence']=evidence
        if metrics.get('backend')=='data':
            metrics['business_read_ms']=details.get('business_read_ms')
            metrics['export_ms']=details.get('export_ms')
        return outcome
    def _current_person(self):
        vision=getattr(self.app,'vision',None)
        if vision is None:return None
        try:
            entries,age,stale=vision.latest_detections()
            if stale or age>1000:return None
            owners=[e for e in entries if e.is_owner and e.owner_id]
            if len(owners)!=1 or len(entries)!=1:return None
            return {'owner_id':str(owners[0].owner_id),'name':str(owners[0].name),'unique':True,'age_seconds':age/1000.}
        except (AttributeError,TypeError,ValueError):return None
    def _local_answer(self,text,request,allow_export,parse_ms,notice='',extra_metrics=None):
        result=self.queries.query(request,allow_export=allow_export)
        self._remember(result)
        if notice:result['analysis_notice']=notice
        metrics=dict(extra_metrics or {},backend='data',query_ms=result.get('query_ms',0))
        metrics['analysis_unavailable']=bool(notice)
        return self._finish(text,{'answer':result['summary']+(' '+notice if notice else ''),
            'source':'本地业务数据','details':result,
            'export_path':result.get('details',{}).get('export',{}).get('path',''),
            'metrics':metrics},parse_ms)
    def handle(self,text,cancelled=lambda:False,on_delta=None):
        parse_started=time.monotonic()
        previous=self.previous if time.monotonic()-self.previous_at<300 else None
        try:
            request=self.queries.parse(text,previous=previous,current_person=self._current_person())
        except NeedsClarification as exc:
            self.reset()
            return self._finish(text,{'answer':str(exc),'source':'业务澄清','details':{'status':'needs_clarification','summary':str(exc)},'metrics':{'backend':'data'}},(time.monotonic()-parse_started)*1000)
        parse_ms=(time.monotonic()-parse_started)*1000
        if not request and not previous and export_authorized(text) and re.search(r'名单|刚才|这些|这份|结果',text):
            return self._finish(text,{'answer':'请先查询并明确班级、场次和名单，再要求导出。','source':'业务澄清','details':{'status':'needs_clarification'},'metrics':{'backend':'data'}},parse_ms)
        follow_action=bool(previous and re.match(r'^(?:那|那么|再|继续|帮我)?(?:比较|对比|导出|导个表|导出来)',text))
        candidate=bool(request) or follow_action or is_business_question(text,has_context=False) or bool(
            re.search(r'班|寝室|宿舍',text) and re.search(r'来齐|到齐|都来了吗|都在吗',text))
        if not candidate:return None
        # A general explanation is not a request to query a local person's data.
        if not request and re.search(r'什么是|原理|算法|训练|如何实现|怎么实现',text):return None
        if self.preprocessor:self.preprocessor.submit(text)
        complex_request=bool(re.search(r'比较|对比|相比|跟.{0,12}比|和.{0,12}比|分析|为什么|再导|导个表|然后|并且',text))
        # Explicit session selectors are a small, deterministic query. Resolve
        # them locally rather than ask a second model to guess an anchor.
        if request and any(request.get(k) for k in ('session_id','session_scope','compare_session_id','compare_session_scope')) and not re.search(r'分析|为什么',text):
            complex_request=False
        if cancelled():return None
        allow_export=export_authorized(text)
        if request and request.get('export') and not allow_export:request['export']=False
        if request and not complex_request:
            return self._local_answer(text,request,allow_export,parse_ms)
        # Queries that need entity/date clarification should not use an extra model round.
        checked=None
        if request:
            checked=self.queries.query(dict(request,export=False),allow_export=False)
            comparison_export=(checked.get('status')=='no_data' and allow_export and request.get('export')
                and checked.get('details',{}).get('comparison',{}).get('status')=='ok')
            if checked.get('status')!='ok' and not comparison_export:
                self._remember(checked)
                return self._finish(text,{'answer':checked['summary'],'source':'本地业务数据','details':checked,'metrics':{'backend':'data'}},parse_ms)
        from .dialog_routing import forbids_cloud
        if forbids_cloud(text):
            if request and checked is not None:
                return self._local_answer(text,request,allow_export,parse_ms,'本轮按要求使用本地数据，未进行云端分析。')
            return self._finish(text,{'answer':'本轮未使用云端，请明确日期、人员或分组后查询本地数据。','source':'业务澄清','details':{},'metrics':{'backend':'data'}},parse_ms)
        if not self.client.api_ready():
            if checked is not None:
                return self._local_answer(text,request,allow_export,parse_ms,'云端分析暂不可用，本次依据本地数据。')
            return self._finish(text,{'answer':'业务分析接口暂不可用，请明确日期和分组进行本地查询。','source':'接口状态','details':{},'metrics':{'backend':'data'}},parse_ms)
        trusted_request=dict((checked or {}).get('request') or request or {})
        # The read-only precheck resolves "本场" to its real ID. The model
        # must inherit that snapshot, but the precheck's export=False is not
        # the user's permission: retain the original explicit export choice.
        if request and 'export' in request:trusted_request['export']=bool(request['export'] and allow_export)
        else:trusted_request.pop('export',None)
        context={'previous_request':previous or {},'current_request':trusted_request,'now':__import__('datetime').datetime.now().astimezone().isoformat(),
            'current_face':self._current_person() or {},'local_hint':self.preprocessor.hint(text) if self.preprocessor else {}}
        outcome=self.tools.run(text,on_delta=None if checked is not None else on_delta,cancelled=cancelled,context=context)
        if request and checked is not None and not outcome.get('results') and not outcome.get('cancelled') and not cancelled():
            return self._local_answer(text,request,allow_export,parse_ms,
                '云端分析暂不可用，本次依据本地数据。',outcome.get('metrics'))
        for result in outcome.get('results',[]):
            self._remember(result)
        if checked is not None and on_delta and not cancelled() and outcome.get('answer'):
            on_delta(outcome['answer'])
        return self._finish(text,outcome,parse_ms)
