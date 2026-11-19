"""Small opt-in hooks; no serial, servo or dialogue changes."""
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time

LOG=logging.getLogger('guard.denseface')

def bootstrap(service):
    path=service.root/'denseface.json'
    if not path.exists():return False
    try:
        config=json.loads(path.read_text(encoding='utf-8'))
        if not config.get('enabled',False):return False
        folder=service.root/'logs';folder.mkdir(exist_ok=True)
        if not any(getattr(h,'denseface_handler',False) for h in LOG.handlers):
            handler=RotatingFileHandler(folder/'denseface.log',maxBytes=2*1024*1024,backupCount=2,encoding='utf-8')
            handler.denseface_handler=True
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
            LOG.addHandler(handler)
        LOG.setLevel(logging.DEBUG if config.get('debug_similarity',False) else logging.INFO)
        from .runtime import DenseRuntime
        service._dense=DenseRuntime(service.root,config)
        service.model_kind='dense-sface128';service.model=service._dense.pipeline
        service.descriptor=service._dense.descriptor
        service.backend_text='CPU · 478点 + SFace128'
        service.embed_backend='opencv-sface-cpu';service.npu_used=False
        service.npu_message='稠密识别使用CPU；未宣称使用Ascend NPU'
        service.ready=True;service.load_error=''
        service._notify('稠密人脸识别已就绪：'+service.descriptor)
    except Exception as exc:
        service.ready=False;service.model_kind='dense-error';service._dense=None
        service.load_error='稠密模型加载失败：'+str(exc)
        service._notify(service.load_error+'；识别保持待命，请检查依赖与模型')
        LOG.exception('dense pipeline startup failed; recognition remains unavailable')
    return True

def latest_exposure(camera):
    if hasattr(camera,'latest_sample'):return camera.latest_sample()
    frame,age=camera.latest_with_age()
    return frame,age,id(frame)
