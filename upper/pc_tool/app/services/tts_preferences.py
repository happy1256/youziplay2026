"""TTS-only hot preferences; never restart the camera or motion controller."""
from dataclasses import replace
import json,math,os,tempfile
from pathlib import Path
from core.config import CONFIG_WRITE_LOCK


def rate_to_length_scale(rate):
    rate=float(rate)
    if not math.isfinite(rate) or not .4<=rate<=2.:
        raise ValueError('语速应在0.4～2.0倍之间')
    return 1./rate


def length_scale_to_rate(length_scale):
    value=float(length_scale)
    if not math.isfinite(value) or not .5<=value<=2.5:
        raise ValueError('Piper语速参数应在0.5～2.5之间')
    return 1./value


def apply_tts_preferences(app,rate,voice='auto',speaker_id=0):
    with CONFIG_WRITE_LOCK:return _apply_tts_preferences(app,rate,voice,speaker_id)

def _apply_tts_preferences(app,rate,voice='auto',speaker_id=0):
    """Call in one serialized background worker. Preserve unrelated settings."""
    config=app.config
    selected=replace(config.tts,piper_length_scale=rate_to_length_scale(rate),
                     piper_voice=str(voice),piper_speaker_id=int(speaker_id))
    selected.validate()
    # Only these fields are persisted; another page's unrelated settings are
    # read at commit time rather than overwritten from an old UI snapshot.
    changes={key:getattr(selected,key) for key in ('piper_length_scale','piper_voice','piper_speaker_id')}
    _persist(config,changes)
    app.tts.apply_config(selected)
    alerts=getattr(app,'alerts',None)
    if alerts is not None and hasattr(alerts,'apply_config'):alerts.apply_config(selected)
    config.tts=selected
    return selected

def apply_hint_preference(app,enabled):
    """Persist only the hint toggle; never stop or restart an active dialogue."""
    with CONFIG_WRITE_LOCK:
        if type(enabled) is not bool:raise ValueError('识别提示开关应为布尔值')
        selected=replace(app.config.tts,recognition_hints_enabled=enabled);selected.validate()
        _persist(app.config,{'recognition_hints_enabled':enabled})
        app.config.tts=selected
        hints=getattr(app,'recognition_hints',None)
        if hints is not None:hints.changed()
    return enabled

def _persist(config,changes):
    target=Path(config.path) if config.path else config.root_dir()/'core/config.json'
    if target.exists():data=json.loads(target.read_text(encoding='utf-8'))
    else:data=config.to_dict()
    data.setdefault('tts',{}).update(changes)
    target.parent.mkdir(parents=True,exist_ok=True)
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=target.parent,
                    prefix=target.name+'.tts-',suffix='.tmp',delete=False) as output:
            temp=Path(output.name)
            json.dump(data,output,ensure_ascii=False,indent=2);output.write('\n')
        os.replace(temp,target);temp=None
    finally:
        if temp is not None:temp.unlink(missing_ok=True)
