#!/usr/bin/env python3
"""Offline A/B replay. No camera, servo commands or real audio are opened.

Run with the original face interpreter. Private face images stay on this device;
the report contains aggregates, never names, feature vectors or face pictures.
The safety image must be a separate public fixture or a locally authorized image.
This is a repeat-image regression/performance check, NOT a field accuracy study.
"""
import argparse,json,os,pathlib,statistics,sys,time
from types import SimpleNamespace
ROOT=pathlib.Path(__file__).resolve().parents[1]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=pathlib.Path,default=ROOT)
    p.add_argument('--app-root',type=pathlib.Path,default=ROOT)
    p.add_argument('--config',type=pathlib.Path)
    p.add_argument('--image',type=pathlib.Path,required=True)
    p.add_argument('--face-image',type=pathlib.Path)
    p.add_argument('--samples',type=int,default=40)
    p.add_argument('--size',type=int,default=640)
    p.add_argument('--output',type=pathlib.Path)
    a=p.parse_args()
    if not 10<=a.samples<=500:raise ValueError('Use 10..500 samples')
    sys.path.insert(0,str(a.app_root.resolve()));sys.path.insert(0,str(a.root.resolve()))
    import cv2,numpy as np
    from safety_yolov8.bridge import SafetyBridge
    from safety_yolov8.config import load_config,DEFAULTS
    from safety_yolov8.ipc import read_json
    image=cv2.imread(str(a.image))
    if image is None:raise ValueError('Cannot read the safety test image')
    cfg=load_config(a.root,a.config);cfg['input_size']=a.size
    # All benchmark event images remain separate from production journals.
    cfg['event_directory']='logs/safety-benchmark-events';cfg['restart_limit']=0
    config_path=a.root/'logs/safety-benchmark-config.json';config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(json.dumps({k:cfg[k] for k in DEFAULTS}),encoding='utf-8')
    stats={'faces':0,'analyzed_frames':0,'detect_fps':0.,'detect_ms':0.}
    voice=[];face_service=None;bridge=None
    ui=SimpleNamespace()
    class Camera:
        def latest_sample(self):return image,0.,int(time.monotonic()*30)
    app=SimpleNamespace(config=SimpleNamespace(root_dir=lambda:a.root,ui=ui),camera=Camera(),
        vision=SimpleNamespace(status=lambda:dict(stats)),
        tts=SimpleNamespace(enqueue=lambda text:voice.append(text) or True,busy=False))
    report={'schema':1,'mode':'offline_repeat_image','field_accuracy_tested':False,
            'size':a.size,'samples':a.samples,'real_audio_played':False}
    def replay(frame,count,publish=True):
        costs=[];recognized=0;faces_count=0
        from app.services.vision import FaceEntry
        for _ in range(count):
            start=time.perf_counter();faces=face_service.detect(frame)
            entries=[FaceEntry(f.box,quality=float(f.quality)) for f in faces]
            face_service._dense.current_frame_id=stats['analyzed_frames']
            face_service._attach_identities(entries,faces,time.monotonic())
            cost=(time.perf_counter()-start)*1000.;costs.append(cost)
            recognized+=sum(bool(e.is_owner and e.name) for e in entries);faces_count+=len(entries)
            stats['analyzed_frames']+=1
            if publish:stats.update(faces=len(entries),detect_ms=cost,detect_fps=1000./statistics.mean(costs[-8:]))
        return {'fps':1000./statistics.mean(costs),'mean_ms':statistics.mean(costs),
                'p95_ms':sorted(costs)[max(0,int(len(costs)*.95)-1)],'faces':faces_count,
                'confirmed_resident_results':recognized}
    try:
        face_frame=None
        if a.face_image:
            from core.config import Config
            from app.services.vision import VisionService
            original=Config.load(a.app_root/'core/config.json',base_dir=a.app_root)
            face_service=VisionService(original.vision,a.app_root);face_service._load()
            if not face_service.ready:raise RuntimeError(face_service.load_error)
            face_frame=cv2.imread(str(a.face_image))
            if face_frame is None:raise ValueError('Cannot read the local face fixture')
            replay(face_frame,10);report['face_before']=replay(face_frame,a.samples)
        bridge=SafetyBridge(app,config_path)
        deadline=time.monotonic()+90
        while time.monotonic()<deadline:
            state=bridge.status()
            if state['stage']=='ready':break
            if state['stage'] in ('degraded','disabled'):raise RuntimeError(state)
            time.sleep(.1)
        else:raise TimeoutError('Safety benchmark worker not ready')
        if face_frame is not None:
            # Equal warm-up after startup/idle resets temporal identity votes.
            # Otherwise two legitimate pending frames would bias this comparison.
            replay(face_frame,5);report['face_with_safety']=replay(face_frame,a.samples)
        # Independently exercise three-frame confirmation and bounded TTS hand-off.
        stats['faces']=0;latencies=[];valid_latencies=[];expired=0;seen=set();started=time.monotonic()
        while time.monotonic()-started<20 and len(seen)<10:
            with bridge.lock:result=dict(bridge.result)
            uid=result.get('frame_id')
            if uid is not None and uid not in seen:
                seen.add(uid);latencies.append(result.get('inference_ms',0.))
                if result.get('reason')=='inference_result_expired':expired+=1
                else:valid_latencies.append(result.get('inference_ms',0.))
            time.sleep(.05)
        state=bridge.status();report['safety']=state
        report['safety_result_count']=len(seen);report['speech_queue_acceptances']=len(voice)
        report['expired_results_discarded']=expired
        if latencies:report['inference']={'mean_ms':statistics.mean(latencies),'min_ms':min(latencies),'max_ms':max(latencies)}
        if valid_latencies:report['fresh_inference']={'mean_ms':statistics.mean(valid_latencies),
            'min_ms':min(valid_latencies),'max_ms':max(valid_latencies)}
        if bridge.folder:
            report['latest_results']=read_json(bridge.folder/'results.json',{})
        bridge.close();bridge=None
        if face_frame is not None:
            replay(face_frame,5)
            report['face_after']=replay(face_frame,a.samples)
            ref=(report['face_before']['fps']+report['face_after']['fps'])/2.
            report['face_fps_ratio']=report['face_with_safety']['fps']/ref
            report['face_fps_reference']='mean of before/after repeated-image FPS'
        output=a.output or a.root/'logs/safety-benchmark.json';output.parent.mkdir(exist_ok=True)
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        # No image paths or resident names are printed.
        print(json.dumps(report,ensure_ascii=False,indent=2))
    finally:
        if bridge:bridge.close()
        if face_service and face_service._dense:face_service._dense.pipeline.close()
        config_path.unlink(missing_ok=True)

if __name__=='__main__':main()
