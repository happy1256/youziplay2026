"""Human-readable query provenance, distinct from hidden model reasoning."""
import json

LABELS={'intent':'查询内容','period':'时间范围','person':'人员','group':'分组','session':'场次',
        'list_status':'名单范围','comparison':'比较范围','start':'开始日期','end':'结束日期',
        'session_id':'场次编号','compare_session_id':'比较场次编号','group_id':'分组编号'}
SENSITIVE=('password','passwd','secret','api_key','authorization','access_token','refresh_token','embedding','feature_vector')

def safe_details(value,depth=0):
    if depth>10:return '（层级过深已省略）'
    if isinstance(value,dict):
        return {str(k):('（已隐藏）' if any(s in str(k).lower() for s in SENSITIVE) else safe_details(v,depth+1))
                for k,v in list(value.items())[:100]}
    if isinstance(value,(tuple,list)):return [safe_details(v,depth+1) for v in value[:100]]
    if isinstance(value,str):return value[:10000]
    if value is None or isinstance(value,(int,float,bool)):return value
    return str(value)[:1000]

def _human(value):
    if isinstance(value,dict):return '；'.join('%s：%s'%(LABELS.get(str(k),k),_human(v)) for k,v in value.items() if v not in (None,'',{},[]))
    if isinstance(value,(tuple,list)):return '、'.join(_human(v) for v in value[:30])
    return str(value)

def readable_evidence(details):
    details=safe_details(details or {})
    queries=details.get('query_evidence') or [details.get('evidence') or details]
    lines=[]
    for i,evidence in enumerate(queries[:8],1):
        if not isinstance(evidence,dict):continue
        if len(queries)>1:lines.append('查询 %d'%i)
        for key,label in [('question','问题'),('route','处理方式'),('conditions','理解到的条件'),
                          ('source_label','数据依据'),('read_at','查询时间'),('session_statuses','场次状态'),
                          ('summary','关键结论'),('limitation','说明')]:
            value=evidence.get(key)
            if value not in (None,'',{},[]):lines.append(label+'：'+_human(value))
        if not evidence.get('summary') and details.get('summary'):lines.append('关键结论：'+str(details['summary']))
        exported=evidence.get('export') or {}
        if isinstance(exported,dict) and exported.get('ready'):
            lines.append('执行结果：导出完成\n文件位置：'+str(exported.get('path','')))
        elif evidence.get('status')=='needs_clarification':lines.append('执行结果：需要补充条件后再查询')
        else:lines.append('执行结果：'+{'ok':'查询完成','no_data':'未找到匹配记录','error':'查询失败'}.get(evidence.get('status'),'已返回查询依据'))
        lines.append('')
    return '\n'.join(lines).strip() or '暂无可显示的查询依据。'

def technical_evidence(details):
    return json.dumps(safe_details(details),ensure_ascii=False,indent=2)[:100000]
