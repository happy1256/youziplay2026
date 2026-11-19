"""Deterministic local-first routing; no model-generated confidence is trusted."""
import re


def forbids_cloud(text):
    text=str(text or '')
    return bool(re.search(r'(?:不要|别|不用|不使用|不许).{0,8}(?:云端|云模型|deep\s*seek|联网|上云|上传)',text,re.I)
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
        r'(?:请|用|使用|让|交给|调用|切换到|换成).{0,8}(?:deep\s*seek|云端(?:模型)?|云模型)',
        r'^(?:deep\s*seek|云端模型)[，,:：\s]+(?:请)?(?:回答|分析|思考|推理|帮我)',
        r'(?:深入|深度|详细|仔细|认真)(?:地)?(?:分析|思考|推理|解释|比较|对比|规划)',
        r'(?:详细|完整|多步骤)(?:的)?(?:方案|推导|论证|设计方案)',
        r'\b(?:use|ask|switch\s+to)\s+(?:deepseek|the\s+cloud|cloud\s+model)\b',
        r'\b(?:in[- ]depth\s+analysis|analy[sz]e\s+in\s+detail|think\s+deeply|detailed\s+analysis)\b',
    )
    return any(re.search(pattern, text, re.I) for pattern in explicit)


def preferred_backend(text, route='auto'):
    if route not in ('auto', 'local', 'api'):
        raise ValueError('未知对话模式')
    if route != 'auto':
        return route
    return 'api' if requests_cloud(text) else 'local'


def may_upgrade_to_api(route, enabled, api_ready, has_final_output, image=False,
                       allow_images=False,cloud_forbidden=False):
    """Only an uncommitted auto/local attempt may escalate after a real failure."""
    return bool(route == 'auto' and enabled and api_ready and not has_final_output and not cloud_forbidden
                and (not image or allow_images))
