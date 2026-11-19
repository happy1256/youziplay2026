"""Worker-local event journal/snapshots. Only confirmed fresh detections enter."""
from datetime import datetime
import json,os,time,uuid
from pathlib import Path
from .ipc import atomic_json

class EventWriter:
    def __init__(self,cfg,run_dir,classes):
        self.cfg=cfg;self.classes=classes;self.folder=Path(cfg['_root'])/cfg['event_directory']
        self.folder.mkdir(parents=True,exist_ok=True);self.outbox=Path(run_dir)/'outbox';self.outbox.mkdir(exist_ok=True)
        self.last_cleanup=0.
        boot=Path('/proc/sys/kernel/random/boot_id')
        self.boot_id=boot.read_text().strip() if boot.exists() else 'unknown'

    def restore_cooldowns(self):
        try:
            data=json.loads((self.folder/'cooldowns.json').read_text())
            if data['boot_id']!=self.boot_id:return {}
            now=time.monotonic()
            return {int(k):float(v) for k,v in data['classes'].items() if 0<=now-float(v)<=self.cfg['cooldown_seconds']}
        except (OSError,ValueError,KeyError,TypeError):return {}

    def write(self,detection,frame,seq,captured_at,inference_ms):
        import cv2
        event_id=uuid.uuid4().hex;stamp=datetime.now().astimezone()
        path=self.folder/('event-'+stamp.strftime('%Y%m%d-%H%M%S-')+event_id+'.jpg')
        if not cv2.imwrite(str(path),frame,[cv2.IMWRITE_JPEG_QUALITY,85]):raise OSError('Safety screenshot write failed')
        os.chmod(path,0o600)
        row={'event_id':event_id,'time':stamp.isoformat(timespec='milliseconds'),'captured_at':captured_at,
             'kind':'weapon_review' if detection.get('review') else 'weapon',
             'frame_id':seq,'class_id':detection['class_id'],'class_name':detection['class_name'],
             'display_name':detection['display_name'],'confidence':detection['confidence'],'box':detection['box'],
             'image_path':str(path),'inference_ms':inference_ms,'confirmation_count':detection['run'],
             'phrase':self.classes[detection['class_id']]['phrase']}
        log=self.folder/('events-'+stamp.strftime('%Y%m%d')+'.jsonl')
        with log.open('a',encoding='utf-8') as stream:stream.write(json.dumps(row,ensure_ascii=False)+'\n')
        os.chmod(log,0o600)
        # Bounded pending voice notices; full event history is already durable.
        pending=sorted(self.outbox.glob('*.json'),key=lambda p:p.stat().st_mtime)
        for old in pending[:-31]:old.unlink(missing_ok=True)
        atomic_json(self.outbox/(event_id+'.json'),row)
        if not detection.get('review'):
            cooldowns=self.restore_cooldowns();cooldowns[detection['class_id']]=time.monotonic()
            atomic_json(self.folder/'cooldowns.json',{'boot_id':self.boot_id,'classes':cooldowns})
        if time.monotonic()-self.last_cleanup>60:self.cleanup();self.last_cleanup=time.monotonic()
        return row

    def cleanup(self):
        images=sorted(self.folder.glob('event-*.jpg'),key=lambda p:p.stat().st_mtime)
        cutoff=time.time()-self.cfg['event_retention_days']*86400
        for index,path in enumerate(images):
            if path.stat().st_mtime<cutoff or index<len(images)-self.cfg['max_event_images']:
                path.unlink(missing_ok=True)
        for path in self.folder.glob('events-*.jsonl'):
            if path.stat().st_mtime<cutoff:path.unlink(missing_ok=True)
