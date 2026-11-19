#!/usr/bin/env python3
"""One-command prepare/validate inside a kernel-limited worker. No camera I/O."""
import argparse,json,os,pathlib,subprocess,sys,tempfile,time,uuid
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from safety_yolov8.config import load_config
from safety_yolov8.resources import Quota
from safety_yolov8.ipc import FrameSlot,atomic_json,read_json

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',type=pathlib.Path,default=ROOT)
    p.add_argument('--config',type=pathlib.Path);p.add_argument('--check-only',action='store_true')
    a=p.parse_args();cfg=load_config(a.root,a.config)
    token='campus-yolo-setup-%d-%s'%(os.getpid(),uuid.uuid4().hex[:8]);quota=Quota(cfg,token)
    folder=pathlib.Path('/dev/shm')/token;folder.mkdir(mode=0o700)
    process=None;slot=None
    try:
        quota.create()
        if a.check_only:print(json.dumps(quota.snapshot(),indent=2));return
        slot=FrameSlot(folder,cfg['frame_max_width']*cfg['frame_max_height']*3,True)
        log=pathlib.Path(cfg['_root'])/'logs/safety';log.mkdir(parents=True,exist_ok=True)
        env=os.environ.copy();env.update(PYTHONPATH=str(a.root.resolve()),OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2')
        with (log/'setup.log').open('ab',buffering=0) as output:
            process=subprocess.Popen([sys.executable,'-m','safety_yolov8.worker','--root',str(a.root.resolve()),
               '--config',cfg['_config_path'],'--run-dir',str(folder),'--prepare-only'],env=env,cwd=a.root,
               stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
            quota.attach(process.pid);atomic_json(folder/'quota-admitted.json',{'pid':process.pid,'hard_quota':True})
            previous=None;started=time.monotonic()
            while process.poll() is None:
                state=read_json(folder/'worker-status.json',{})
                if state.get('stage')!=previous:
                    print(json.dumps(state,ensure_ascii=False),flush=True);previous=state.get('stage')
                if time.monotonic()-started>cfg['startup_timeout_seconds']:raise TimeoutError('Setup timed out; see logs/safety/setup.log')
                time.sleep(.25)
            state=read_json(folder/'worker-status.json',{})
            print(json.dumps({'exit_code':process.returncode,'worker':state,'quota':quota.snapshot()},ensure_ascii=False,indent=2))
            if process.returncode:raise RuntimeError('Safety setup failed in isolation; see logs/safety/setup.log')
    finally:
        if process is not None and process.poll() is None:
            try:os.killpg(process.pid,9)
            except ProcessLookupError:pass
            process.wait(timeout=3)
        quota.close()
        if slot:slot.close()
        for child in folder.iterdir():
            if child.is_dir():child.rmdir()
            else:child.unlink()
        folder.rmdir()

if __name__=='__main__':main()
