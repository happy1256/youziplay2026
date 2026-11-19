"""Strict external configuration; no edits to the face configuration/model."""
import json,math
from pathlib import Path

DEFAULTS={
 'enabled':True,'weights':'safety_yolov8/assets/yolov8n.onnx','classes_file':'safety_classes.json',
 'backend':'auto','prefer_onnx':True,'input_size':640,'confidence':.35,'nms_iou':.45,
 'max_detections':20,'candidate_limit':1000,'threads':2,'opencv_threads':1,
 'face_priority_weight':.70,'safety_cpu_fraction':.30,'require_hard_quota':True,
 'worker_memory_mb':768,'setup_memory_mb':2048,'nice':10,
 'default_stride':5,'low_load_stride':3,'high_load_stride':10,'max_fps':2.,
 'cpu_low':.50,'cpu_high':.75,'cpu_pause':.90,'cpu_resume':.85,
 'face_min_fps_ratio':.95,'face_latency_budget_ms':250.,'face_pause_seconds':2.,
 'confirmation_frames':3,'confirmation_seconds':1.0,'confirmation_iou':.30,'confirmation_gap_seconds':4.,
 'cooldown_seconds':15.,'max_input_age_seconds':.5,'max_result_age_seconds':2.,
 'frame_max_width':1920,'frame_max_height':1080,'worker_timeout_seconds':180.,'startup_timeout_seconds':1200.,
 'status_poll_seconds':.1,'auto_install':True,'auto_download':True,
 'environment':'../runtime/yolov8-safety-venv','bootstrap_python':'/usr/local/miniconda3/bin/python3',
 'pip_indexes':['https://pypi.org/simple','https://mirrors.aliyun.com/pypi/simple'],
 'custom_sha256':'','allow_openvino':False,'strict_class_mapping':True,
 'labels_file':'','om_device_id':0,
 'event_directory':'logs/safety','event_retention_days':7,'max_event_images':2000,
 'speak_when_tts_busy':True,'alert_max_age_seconds':15.,'draw_enabled':True,
 'restart_limit':2,'restart_backoff_seconds':10.,'track_threat':False
}

def load_config(root,path=None):
    root=Path(root).resolve();path=Path(path) if path else root/'safety_yolov8.json'
    values=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    unknown=set(values)-set(DEFAULTS)
    if unknown:raise ValueError('Unknown safety settings: '+','.join(sorted(unknown)))
    cfg=dict(DEFAULTS,**values);validate(cfg)
    cfg['_root']=str(root);cfg['_config_path']=str(path.resolve())
    return cfg

def validate(c):
    for key in ('confidence','nms_iou','confirmation_iou'):
        if not isinstance(c[key],(int,float)) or not math.isfinite(c[key]) or not 0<c[key]<=1:raise ValueError(key)
    if not 0<c['safety_cpu_fraction']<=.30 or not .70<=c['face_priority_weight']<1:
        raise ValueError('Safety CPU cap must be <=30%, face priority >=70%')
    if c['safety_cpu_fraction']+c['face_priority_weight']>1.000001:raise ValueError('Invalid resource weights')
    if type(c['om_device_id']) is not int or c['om_device_id']<0:raise ValueError('om_device_id must be a non-negative int')
    if c['require_hard_quota'] is not True:raise ValueError('Hard safety quota is mandatory; uncapped fallback is not allowed')
    if not 0<c['cpu_low']<c['cpu_high']<c['cpu_pause']<=1 or not c['cpu_high']<c['cpu_resume']<c['cpu_pause']:
        raise ValueError('Invalid load bands/hysteresis')
    for key in ('threads','opencv_threads'):
        if type(c[key]) is not int or not 1<=c[key]<=2:raise ValueError('At most 2 inference threads')
    if type(c['confirmation_frames']) is not int or c['confirmation_frames']<3:raise ValueError('Need at least 3 independent detections')
    if type(c['input_size']) is not int or not 160<=c['input_size']<=1280 or c['input_size']%32:raise ValueError('input_size must be divisible by 32')
    for key in ('max_fps','confirmation_seconds','confirmation_gap_seconds','cooldown_seconds','max_input_age_seconds',
                'max_result_age_seconds','worker_timeout_seconds','startup_timeout_seconds','status_poll_seconds','face_pause_seconds','alert_max_age_seconds'):
        if not math.isfinite(float(c[key])) or c[key]<=0:raise ValueError(key)
    for key in ('default_stride','low_load_stride','high_load_stride','max_detections','candidate_limit',
                'frame_max_width','frame_max_height','event_retention_days','max_event_images'):
        if type(c[key]) is not int or c[key]<1:raise ValueError(key)
    if not c['low_load_stride']<=c['default_stride']<=c['high_load_stride']:raise ValueError('Invalid sampling order')
    if not 128<=c['worker_memory_mb']<=c['setup_memory_mb']<=4096:raise ValueError('Memory limits')
    if c['frame_max_width']*c['frame_max_height']>4096*2160:raise ValueError('Shared image buffer too large')
    if c['backend'] not in ('auto','om','onnx','openvino','pt'):raise ValueError('Unknown backend')
    if not 0<c['face_min_fps_ratio']<=1 or not 0<=c['nice']<=19:raise ValueError('Priority configuration')
    if c['custom_sha256'] and (len(c['custom_sha256'])!=64 or any(x not in '0123456789abcdef' for x in c['custom_sha256'])):
        raise ValueError('custom_sha256 must be lowercase SHA256')

def resolve(cfg,key):return (Path(cfg['_root'])/cfg[key]).resolve()

def load_classes(cfg):
    raw=json.loads(resolve(cfg,'classes_file').read_text(encoding='utf-8'))
    rows=raw['classes'] if isinstance(raw,dict) and 'classes' in raw else raw
    result={}
    for row in rows:
        key=int(row['id'])
        if key<0 or key in result:raise ValueError('Invalid/duplicate class ID')
        if not row.get('model_name') or not row.get('display_name'):raise ValueError('Class names required')
        if not row.get('enabled',True):continue
        item=dict(row);item['phrase']=' '.join(str(item.get('phrase','')).split())
        threshold=float(item.get('min_confidence',cfg['confidence']))
        if not math.isfinite(threshold) or not 0<threshold<=1:raise ValueError('min_confidence must be in (0,1]')
        if item.get('review_low') is not None:
            low=float(item['review_low'])
            if not math.isfinite(low) or not 0<low<threshold:raise ValueError('review_low must be below min_confidence')
        if not item['phrase'] or len(item['phrase'])>80:raise ValueError('Spoken warning must contain 1..80 characters')
        result[key]=item
    if not result:raise ValueError('No enabled safety classes')
    return result
