def safety_badge(state):
    stage=state.get('stage','disabled');worker=state.get('worker') or {}
    providers=state.get('providers') or worker.get('providers') or []
    npu=any('ascend' in str(value).lower() or 'npu' in str(value).lower() for value in providers)
    label={'paused':'暂停','disabled':'已关闭','starting':'启动中','degraded':'故障隔离','error':'故障隔离'}.get(stage)
    if not label:label='NPU就绪' if npu else 'CPU就绪'
    stride=state.get('stride')
    if stage=='ready' and stride and stride>1:label+=' / 降采样1:%d'%stride
    ms=state.get('inference_ms',worker.get('inference_ms'))
    if ms is not None:label+=' / %.0fms'%ms
    return label,stage=='ready'
