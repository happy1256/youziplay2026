"""Deterministic local-first routing; no model-generated confidence is trusted."""
import re


def api_thinking_enabled(config, text):
    """Choose reasoning locally, without an extra classification API request."""
    if not config.api_thinking:return False
    if not getattr(config,'api_auto_thinking',False):return True
    text=str(text or '').strip()
    if re.search(r'(?:不(?:用|要)|无需).{0,5}(?:深度)?思考|直接回答|快速回答|\b(?:answer directly|no reasoning)\b',text,re.I):
        return False
    return len(text)>160 or bool(re.search(
        r'(?:深入|深度|详细|仔细|认真|分步骤|一步步|逐步).{0,12}'
        r'(?:分析|思考|推理|解释|比较|对比|规划|排查|解决|设计|推导|计算|证明|展开|方案)'
        r'|(?:分析|推理|推导|排查|证明|设计).{0,40}(?:分步骤|一步步|逐步)'
        r'|(?:比较|对比|评估|权衡).{0,80}(?:优缺点|利弊|风险|取舍|成本|性能|方案)'
        r'|\b(?:think deeply|in.depth analysis|step.by.step|derive|prove)\b',text,re.I))


def forbids_cloud(text):
    text=str(text or '')
    return bool(re.search(r'(?:不要|别|不用|不使用|不许).{0,8}(?:云端|云模型|deep\s*seek|api|联网|上云|上传)',text,re.I)
                or re.search(r'(?:只|仅|完全).{0,4}(?:本地|离线)',text))


def requests_cloud(text):
    """Recognize a deliberate cloud/deeper-analysis request, not every question.

    Merely mentioning a cloud provider or asking "why" stays local. Existing
    database/device handlers run before this policy and remain authoritative.
    """
    text = str(text or '').strip()
    if forbids_cloud(text):
        return False
    explicit = (
        r'(?:请|用|使用|让|交给|调用|切换到|换成).{0,8}(?:deep\s*seek|api|云端(?:模型)?|云模型)',
        r'^(?:deep\s*seek|云端模型)[，,:：\s]+(?:请)?(?:回答|分析|思考|推理|帮我)',
        r'(?:深入|深度|详细|仔细|认真)(?:地)?(?:分析|思考|推理|解释|比较|对比|规划)',
        r'(?:详细|完整|多步骤)(?:的)?(?:方案|推导|论证|设计方案)',
        r'\b(?:use|ask|switch\s+to)\s+(?:deepseek|the\s+cloud|cloud\s+model)\b',
        r'\b(?:in[- ]depth\s+analysis|analy[sz]e\s+in\s+detail|think\s+deeply|detailed\s+analysis)\b',
    )
    if any(re.search(pattern, text, re.I) for pattern in explicit):
        return True
    # A multi-step comparison/design request goes straight to the stronger
    # backend; first making the small model classify it adds avoidable latency.
    complex_tasks = (
        r'(?:比较|对比|评估|权衡).{0,80}(?:优缺点|利弊|风险|取舍|成本|性能|方案|选择|建议)',
        r'(?:设计|制定|规划).{0,80}(?:完整|详细|步骤|实施|系统|方案)',
        r'(?:分步骤|一步步|逐步).{0,60}(?:分析|推导|排查|证明|解决|设计|计算)',
        r'(?:分析|推导|排查|证明|解决|设计).{0,60}(?:分步骤|一步步|逐步)',
        r'\b(?:compare|evaluate|weigh)\b.{0,100}\b(?:tradeoffs?|pros|cons|risks?|costs?|recommend)\b',
        r'\b(?:step[- ]by[- ]step|multi[- ]step)\b.{0,80}\b(?:analy[sz]e|derive|prove|diagnose|design|solve)\b',
    )
    return len(text)>160 or any(re.search(pattern, text, re.I) for pattern in complex_tasks)


def preferred_backend(text, route='auto', history_chars=0):
    if route not in ('auto', 'local', 'api'):
        raise ValueError('未知对话模式')
    if route != 'auto':
        return route
    text=str(text or '').strip()
    if forbids_cloud(text):return 'local'
    if requests_cloud(text):return 'api'
    try:long_context=int(history_chars)>800
    except (TypeError,ValueError,OverflowError):long_context=False
    if long_context:
        refers_back=bool(re.search(r'继续|接着|刚才|上面|之前|前面|这个|那个|这些|上述|综合|'
                                  r'\b(?:continue|previous|above|earlier|that|those)\b',text,re.I))
        complex_followup=bool(re.search(r'分析|解释|总结|比较|对比|完善|优化|推导|方案|建议|规划|展开|'
                                       r'\b(?:analy[sz]e|explain|summari[sz]e|compare|expand|improve|plan)\b',text,re.I))
        if refers_back and complex_followup:return 'api'
    return 'local'


def may_upgrade_to_api(route, enabled, api_ready, has_final_output, image=False,
                       allow_images=False,cloud_forbidden=False):
    """Only an uncommitted auto/local attempt may escalate after a real failure."""
    return bool(route == 'auto' and enabled and api_ready and not has_final_output and not cloud_forbidden
                and (not image or allow_images))
