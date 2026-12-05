"""Passive software soak recorder. Never authorizes tracking or raw PWM.

Run on the board after deployment; timestamps use its monotonic clock.
Real distance, angular response and acoustic onset require separate evidence.
"""
from pathlib import Path
import argparse,json,math,os,socket,statistics,time

def rpc(path,op,**fields):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
        connection.settimeout(3);connection.connect(str(path))
        connection.sendall(json.dumps(dict(op=op,**fields)).encode()+b'\n')
        with connection.makefile('rb') as stream:
            raw=stream.readline(2*1024*1024+1)
        if len(raw)>2*1024*1024:raise ValueError('IPC response too large')
    result=json.loads(raw)
    if not result.get('ok'):raise ValueError('Read-only IPC failed')
    return result

def quantile(values,p):
    values=sorted(float(v) for v in values if isinstance(v,(float,int)) and math.isfinite(v))
    return values[max(0,math.ceil(len(values)*p)-1)] if values else None

def resource_sample(pid,previous=None):
    result={'pid':pid};now=time.monotonic()
    try:
        values={line.split(':',1)[0]:line.split(':',1)[1].strip() for line in Path('/proc/%d/status'%pid).read_text().splitlines() if ':' in line}
        result['rss_kib']=int(values['VmRSS'].split()[0]);result['threads']=int(values['Threads'])
        raw=Path('/proc/%d/stat'%pid).read_text().rsplit(')',1)[1].split()
        ticks=(int(raw[11])+int(raw[12]))/os.sysconf('SC_CLK_TCK')
        if previous and previous.get('pid')==pid and now>previous['at']:
            result['cpu_percent_one_core']=max(0.,100*(ticks-previous['cpu_seconds'])/(now-previous['at']))
        result.update(at=now,cpu_seconds=ticks)
    except (OSError,KeyError,ValueError):result['unavailable']=True
    temperatures=[]
    for p in Path('/sys/class/thermal').glob('thermal_zone*/temp'):
        try:temperatures.append(float(p.read_text())/1000.)
        except (OSError,ValueError):pass
    result['maximum_temperature_c']=max(temperatures) if temperatures else None
    return result

def summarize(records,planned):
    good=[r for r in records if r.get('fresh') and r.get('status_ok')]
    duration=records[-1]['at']-records[0]['at'] if len(records)>1 else 0.
    metrics={}
    for key in ('ui_lag_ms','face_age_ms','ui_lag_p95_ms','face_age_p95_ms'):
        values=[r['performance'].get(key) for r in good]
        finite=[x for x in values if isinstance(x,(float,int)) and math.isfinite(x)]
        metrics[key]={'p50':quantile(finite,.5),'p95':quantile(finite,.95),'max':max(finite) if finite else None,'samples':len(finite)}
    coverage=len(good)/len(records) if records else 0.
    completed=duration>=planned-.5
    ui=metrics['ui_lag_p95_ms'];age=metrics['face_age_p95_ms']
    sufficient=completed and coverage>=.99 and len(good)>=min(20,max(2,int(planned)))
    unexpected=sum(bool(r.get('unexpected_tracking')) for r in records)
    metrics_pass=ui['max'] is not None and ui['max']<80 and age['max'] is not None and age['max']<300
    return {'planned_seconds':planned,'observed_seconds':duration,'samples':len(records),'fresh_samples':len(good),
        'collection_completed':completed,'fresh_coverage_ratio':coverage,
        'software_soak_pass':bool(sufficient and metrics_pass and not unexpected),
        'software_soak_criteria':'completed planned duration; fresh coverage >=99%; >=20 samples for long runs; reported UI window P95<80ms and vision window P95<300ms; no unexpected tracking',
        'software_observation_only':True,
        'motion_requested_by_harness':False,'metrics':metrics,
        'stale_or_failed_samples':len(records)-len(good),
        'unexpected_tracking_samples':unexpected,
        'metric_note':'1Hz passive snapshots. Window P95 values are summarized separately, not pooled as raw latency samples.',
        'unmeasured':['human_distance_accuracy','mechanical_angle','mechanical_stop','real_unplug','board_cold_boot','acoustic_onset']}

def collect(args):
    args.out.mkdir(parents=True,exist_ok=True)
    destination=args.out/'soak.jsonl'
    if destination.exists():raise FileExistsError('Output already exists; choose a new evidence directory')
    try:os.nice(10)
    except (AttributeError,OSError):pass
    began=time.monotonic();deadline=began+args.duration;records=[];previous=None;qwen_previous=None;cursor=0;evidence_session=None
    with destination.open('x',encoding='utf-8') as stream:
        while True:
            now=time.monotonic();record={'at':now,'elapsed':now-began,'wall_time':time.strftime('%Y-%m-%dT%H:%M:%S%z'),'status_ok':False,'fresh':False,'performance':{}}
            try:
                perf=json.loads(args.performance.read_text());record['performance']={k:perf.get(k) for k in (
                    'updated_monotonic','startup_phase','process_id','ui_lag_ms','ui_lag_p50_ms','ui_lag_p95_ms','ui_lag_samples',
                    'face_age_ms','face_age_p50_ms','face_age_p95_ms','face_age_samples','face_stale','face_time_kind',
                    'detect_ms','detect_fps','identity_dropped','threads','tracking','attendance_mode','ui_callbacks_dropped')}
                record['fresh']=0<=now-perf.get('updated_monotonic',0)<3
                status=rpc(args.socket,'status');record['status_ok']=True;state=status['state']
                g=state.get('gimbal') or {};record['gimbal']={k:g.get(k) for k in ('state','healthy','firmware_version','visual_pending','pan_us','tilt_us','stats')}
                record['visual_timing']=state.get('visual_timing',{})
                record['unexpected_tracking']=bool(state.get('tracking'))
                if record['unexpected_tracking']:
                    record['protective_stop']=rpc(args.socket,'stop').get('stopped',False)
                evidence=rpc(args.socket,'evidence',limit=128,after_id=cursor)
                record['evidence']=evidence.get('evidence',evidence.get('data',{}))
                content=record['evidence'];events=content.get('events',content.get('records',[])) if isinstance(content,dict) else []
                if isinstance(content,dict) and evidence_session!=content.get('session'):
                    evidence_session=content.get('session');cursor=0
                if events:cursor=max(cursor,max(int(e.get('id',0)) for e in events))
                record['resources']=resource_sample(int(perf.get('process_id') or args.pid),previous);previous=record['resources'] if not record['resources'].get('unavailable') else None
                if args.qwen_pid:
                    record['qwen_resources']=resource_sample(args.qwen_pid,qwen_previous)
                    qwen_previous=record['qwen_resources'] if not record['qwen_resources'].get('unavailable') else None
            except Exception as exc:record['error_type']=type(exc).__name__
            records.append(record);stream.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n');stream.flush()
            if len(records)%30==0:
                print(json.dumps({'elapsed_seconds':round(now-began),'samples':len(records),'fresh':record['fresh'],'status_ok':record['status_ok']},ensure_ascii=False),flush=True)
            if time.monotonic()>=deadline:break
            time.sleep(min(1.,max(0.,deadline-time.monotonic())))
    report=summarize(records,args.duration)
    (args.out/'soak-summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False),flush=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket',type=Path,default=Path('logs/acceptance.sock'))
    parser.add_argument('--performance',type=Path,default=Path('/dev/shm/guard-performance-0.json'))
    parser.add_argument('--duration',type=float,default=1800)
    parser.add_argument('--pid',type=int,required=True)
    parser.add_argument('--qwen-pid',type=int,default=0)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    if not 1<=args.duration<=7200:parser.error('duration must be 1..7200 seconds')
    collect(args)

if __name__=='__main__':main()
