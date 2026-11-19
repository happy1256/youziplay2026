"""NPU soak using the existing live feeder; never opens another camera or serial port."""
import argparse,json,statistics,sys,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from safety_yolov8.ipc import read_json,atomic_json

def sample(root):
    state=read_json(root/'logs/safety-controller.json',{})
    pid=state.get('pid');proc=Path('/proc')/str(pid)
    if not pid or not proc.is_dir():raise RuntimeError('Safety worker is not running')
    info={line.split(':',1)[0]:line.split(':',1)[1].strip() for line in (proc/'status').read_text().splitlines() if ':' in line}
    worker=state.get('worker') or {}
    temps={}
    for zone in Path('/sys/class/thermal').glob('thermal_zone*'):
        try:temps[(zone/'type').read_text().strip()]=int((zone/'temp').read_text())/1000.
        except (OSError,ValueError):pass
    return dict(at=time.monotonic(),pid=pid,stage=state.get('stage'),inference_ms=worker.get('inference_ms'),
        rss_kb=int(info.get('VmRSS','0 kB').split()[0]),fds=len(list((proc/'fd').iterdir())),
        providers=worker.get('providers',[]),processed=worker.get('processed',0),restarts=state.get('restarts',0),temperatures=temps)

def evaluate(rows,allow_cpu=False):
    errors=[]
    if len({r['pid'] for r in rows})!=1 or any(r['restarts'] for r in rows):errors.append('worker restarted')
    if not allow_cpu and not all(any('ascend' in p.lower() or 'npu' in p.lower() for p in r['providers']) for r in rows):
        errors.append('Ascend NPU provider was not active throughout')
    if rows[-1]['processed']<=rows[0]['processed']:errors.append('no inference progress')
    steady=rows[len(rows)//4:]
    xs=[(r['at']-steady[0]['at'])/60. for r in steady];ys=[r['rss_kb']/1024. for r in steady]
    mx=sum(xs)/len(xs);my=sum(ys)/len(ys)
    denominator=sum((x-mx)**2 for x in xs)
    slope=sum((x-mx)*(y-my) for x,y in zip(xs,ys))/denominator if denominator else 0.
    growth=ys[-1]-ys[0]
    if slope>.5 and growth>64:errors.append('sustained RSS growth >0.5 MiB/min and >64 MiB')
    if max(r['fds'] for r in steady)-min(r['fds'] for r in steady)>16:errors.append('descriptor growth >16')
    return dict(passed=not errors,errors=errors,rss_slope_mib_per_min=slope,rss_growth_mib=growth)

def main():
    p=argparse.ArgumentParser();p.add_argument('--minutes',type=float,default=30)
    p.add_argument('--interval',type=float,default=10);p.add_argument('--allow-cpu',action='store_true')
    p.add_argument('--smoke-seconds',type=float,default=0)
    p.add_argument('--report',type=Path,default=Path('logs/soak-safety.json'));args=p.parse_args()
    if not 30<=args.minutes<=60:p.error('minutes must be 30..60')
    if not 1<=args.interval<=60:p.error('interval must be 1..60')
    root=Path(__file__).resolve().parents[1]
    duration=args.smoke_seconds or args.minutes*60;rows=[];deadline=time.monotonic()+duration
    report=args.report if args.report.is_absolute() else root/args.report
    while True:
        row=sample(root);rows.append(row);print(json.dumps(row,ensure_ascii=False),flush=True)
        atomic_json(report,dict(completed=False,long_soak=not bool(args.smoke_seconds),samples=rows))
        if time.monotonic()>=deadline:break
        time.sleep(min(args.interval,max(0,deadline-time.monotonic())))
    result=evaluate(rows,args.allow_cpu)
    result.update(completed=True,long_soak=not bool(args.smoke_seconds),duration_seconds=rows[-1]['at']-rows[0]['at'],samples=rows)
    atomic_json(report,result)
    if not result['passed']:raise SystemExit('; '.join(result['errors']))

if __name__=='__main__':main()
