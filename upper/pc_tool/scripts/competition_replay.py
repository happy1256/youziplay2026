"""Deterministic scheduling illustration, never a real hardware benchmark."""
from collections import deque
import argparse,json,math
from pathlib import Path

def simulate(policy,frame_hz=30.,work_ms=120.,duration=10.):
    if policy not in ('fifo','latest') or frame_hz<=0 or work_ms<=0 or duration<=0:raise ValueError('Invalid replay parameters')
    arrivals=[i/frame_hz for i in range(int(frame_hz*duration))];queue=deque();index=0;now=0.;ages=[];peak=0;dropped=0
    while now<duration:
        while index<len(arrivals) and arrivals[index]<=now+1e-9:
            if policy=='latest' and queue:queue.clear();dropped+=1
            queue.append(arrivals[index]);index+=1;peak=max(peak,len(queue))
        if not queue:
            if index==len(arrivals):break
            now=arrivals[index];continue
        captured=queue.popleft();now+=work_ms/1000.;ages.append((now-captured)*1000.)
    values=sorted(ages)
    return {'policy':policy,'results':len(ages),'pending_peak':peak,'dropped':dropped,
            'result_age_p50_ms':values[max(0,math.ceil(len(values)*.5)-1)] if values else None,
            'result_age_p95_ms':values[max(0,math.ceil(len(values)*.95)-1)] if values else None}

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--out',type=Path,required=True);args=p.parse_args()
    result={'kind':'deterministic_scheduling_simulation','hardware_connected':False,
        'assumptions':{'input_fps':30,'analysis_ms':120,'duration_seconds':10},
        'results':[simulate('fifo'),simulate('latest')],
        'limitation':'Illustrative simulation only. Not real camera latency, mechanical motion or a pre-change measurement.'}
    args.out.parent.mkdir(parents=True,exist_ok=True);args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
