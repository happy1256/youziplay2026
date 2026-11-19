"""Dedicated subprocess. Heavy imports happen ONLY after quota admission."""
import argparse,json,os,signal,sys,time,traceback
from pathlib import Path

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True)
    parser.add_argument('--config',required=True);parser.add_argument('--run-dir',required=True)
    parser.add_argument('--prepared-env',action='store_true');parser.add_argument('--model-ready',default='')
    parser.add_argument('--prepare-only',action='store_true')
    args=parser.parse_args();folder=Path(args.run_dir);folder.mkdir(parents=True,exist_ok=True)
    # Never initialize BLAS/OpenMP/ORT before inherited environment limits.
    os.environ.update(OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2',
                      NUMEXPR_NUM_THREADS='2',VECLIB_MAXIMUM_THREADS='2',
                      YOLO_CONFIG_DIR=str(Path(args.root)/'.safety-cache/ultralytics'))
    from .config import load_config,load_classes
    from .ipc import atomic_json
    cfg=load_config(args.root,args.config)
    os.environ['OMP_NUM_THREADS']=str(cfg['threads']);os.environ['OPENBLAS_NUM_THREADS']=str(cfg['threads'])
    parent=os.getppid()
    deadline=time.monotonic()+20
    while not (folder/'quota-admitted.json').exists():
        if os.getppid()!=parent or time.monotonic()>deadline:return 3
        time.sleep(.05)
    admission=json.loads((folder/'quota-admitted.json').read_text())
    if admission.get('pid')!=os.getpid() or not admission.get('hard_quota'):return 3
    if hasattr(os,'setpriority'):os.setpriority(os.PRIO_PROCESS,0,cfg['nice'])
    def status(stage,message='',**extra):
        atomic_json(folder/'worker-status.json',dict(stage=stage,message=message,pid=os.getpid(),
                    updated_at=time.monotonic(),**extra))
    status('starting','Quota admitted')
    from .provision import ensure_environment,prepare_model
    if not args.prepared_env:
        interpreter=ensure_environment(cfg,status)
        command=[str(interpreter),'-m','safety_yolov8.worker','--root',args.root,'--config',args.config,
                 '--run-dir',args.run_dir,'--prepared-env']
        if args.prepare_only:command.append('--prepare-only')
        from .cann import cann_env
        os.environ.update(cann_env(os.environ))  # ensure NPU libs are on the exec'd worker
        os.execv(str(interpreter),command)
    path=Path(args.model_ready) if args.model_ready else prepare_model(cfg,status)
    if path.suffix=='.onnx' and 'torch' in sys.modules and not args.model_ready:
        # Export-time PyTorch memory is not kept beside the small ORT runtime.
        command=[sys.executable,'-m','safety_yolov8.worker','--root',args.root,'--config',args.config,
            '--run-dir',args.run_dir,'--prepared-env','--model-ready',str(path)]
        if args.prepare_only:command.append('--prepare-only')
        os.execv(sys.executable,command)
    status('loading','Loading isolated YOLOv8 detector')
    classes=load_classes(cfg)
    from .detector import OnnxDetector,PtDetector,OmDetector
    detector=(PtDetector if path.suffix=='.pt' else OmDetector if path.suffix=='.om' else OnnxDetector)(path,cfg,classes)
    from .policy import Confirmations
    from .events import EventWriter
    from .ipc import FrameSlot
    confirmations=Confirmations(cfg);events=EventWriter(cfg,folder,classes)
    confirmations.cooldowns.update(events.restore_cooldowns())
    fields={'providers':detector.providers,'input_size':detector.size,'weights':str(path),
            'class_ids':list(classes),'threads':cfg['threads']}
    status('ready','Safety detector ready',**fields)
    if args.prepare_only:return 0
    slot=FrameSlot(folder,cfg['frame_max_width']*cfg['frame_max_height']*3)
    done=[False]
    signal.signal(signal.SIGTERM,lambda *unused:done.__setitem__(0,True))
    last_heartbeat=time.monotonic();failures=0;processed=0
    try:
        while not done[0] and not (folder/'stop').exists() and os.getppid()==parent:
            packet=None;frame=None
            with slot.latest() as packet:
                if packet is not None:
                    frame,seq,captured_at=packet;now=time.monotonic()
                    if not 0<=now-captured_at<=cfg['max_input_age_seconds']:continue
                    try:
                        started=time.monotonic();detections=detector.predict(frame)
                        cost=(time.monotonic()-started)*1000.;completed=time.monotonic()
                        if completed-captured_at>cfg['max_result_age_seconds']:
                            confirmations.tracks=[]
                            atomic_json(folder/'results.json',{'captured_at':captured_at,'frame_id':seq,'detections':[],
                                'reason':'inference_result_expired','inference_ms':cost})
                            continue
                        alerts=confirmations.update(detections,seq,captured_at,completed)
                        atomic_json(folder/'results.json',{'captured_at':captured_at,'frame_id':seq,
                            'source_shape':list(frame.shape[:2]),'inference_ms':cost,'detections':confirmations.tracks})
                        for alert in alerts:events.write(alert,frame,seq,captured_at,cost)
                        processed+=1;failures=0
                        status('ready','Safety detector ready',processed=processed,inference_ms=cost,**fields)
                        last_heartbeat=time.monotonic()
                    except Exception:
                        failures+=1;traceback.print_exc();confirmations.tracks=[]
                        status('error','Inference error; safety isolated',failures=failures,**fields)
                        if failures>=3:return 4
            packet=None;frame=None
            if time.monotonic()-last_heartbeat>1:
                status('ready','Waiting for fresh sampled frames',processed=processed,**fields);last_heartbeat=time.monotonic()
            time.sleep(.02)
    finally:
        packet=None;frame=None;slot.close()
    return 0

if __name__=='__main__':
    try:raise SystemExit(main())
    except Exception as exc:
        traceback.print_exc()
        try:
            from .ipc import atomic_json
            where=Path(sys.argv[sys.argv.index('--run-dir')+1])
            atomic_json(where/'worker-status.json',{'stage':'failed','message':str(exc),'updated_at':time.monotonic(),'pid':os.getpid()})
        except Exception:pass
        raise SystemExit(2)
