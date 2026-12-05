"""Local advisory-label benchmark; no camera, motors or cloud requests."""
from pathlib import Path
import argparse,json,sys,time
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from core.config import Config
from app.services.qwen_preprocess import QwenPreprocessor
from app.services.business_dialog import BusinessDialog

CASES=[('今天识别到多少个陌生人','B'),('查询今天考勤','B'),('演示班谁没签到','B'),
       ('导出演示班今天的考勤','B'),('昨天有多少条告警','B'),('查询登记住户人数','B'),
       ('刚才识别到的人今天来过几次','B'),('一班今天谁没到和昨天比较','B'),
       ('你好','C'),('你是谁','C'),('讲一个笑话','C'),('今天心情不好安慰我一下','C'),
       ('什么是人工智能','C'),('今天天气怎么样','C'),('介绍一下你的功能','C'),('再见','C')]

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=Path('core/config.json'))
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--production-db',type=Path,default=Path('data/opi_host.db'))
    args=parser.parse_args();root=Path(__file__).resolve().parent.parent
    config=Config.load(args.config,base_dir=root);pre=QwenPreprocessor(config)
    # Measure admission without starting a second competing warm-up worker;
    # execute the actual classifier sequentially on the existing local service.
    pre.start=lambda:None
    app=SimpleNamespace(config=config,data=SimpleNamespace(store=SimpleNamespace(path=args.production_db.resolve())))
    # These candidate parses perform read-only queries and never execute export.
    from app.services.business_queries import BusinessQueries
    queries=BusinessQueries(args.production_db.resolve())
    records=[]
    for text,truth in CASES:
        began=time.monotonic()
        try:candidate=bool(queries.parse(text))
        except Exception:candidate=False
        off_ms=(time.monotonic()-began)*1000
        began=time.monotonic();pre.submit(text);submit_ms=(time.monotonic()-began)*1000
        try:pre._jobs.get_nowait();pre._jobs.task_done()
        except Exception:pass
        try:hint=pre._classify(text,timeout=15)
        except Exception as exc:hint={'label':None,'error_type':type(exc).__name__,'seconds':time.monotonic()-began}
        records.append({'question':text,'expected':truth,'local_candidate':candidate,'disabled_parse_ms':round(off_ms,3),
                        'enabled_advisory_submit_ms':round(submit_ms,3),'hint':hint,'correct':hint.get('label')==truth})
        print(json.dumps({'case':len(records),'correct':records[-1]['correct'],'hint_seconds':hint.get('seconds')},ensure_ascii=False),flush=True)
    pre.stop()
    result={'kind':'local_advisory_benchmark','cases':records,'case_count':len(records),
            'correct':sum(r['correct'] for r in records),'accuracy_including_timeout':sum(r['correct'] for r in records)/len(records),
            'cloud_requests':0,'uses_production_records_in_prompt':False,'physical_acceptance':False,
            'limitation':'Small labeled intent set; not identity accuracy or end-to-end API latency. Enabled submit measures bounded queue admission, classifier measured separately. Shared service remains resident; RSS/CPU is recorded by concurrent soak.'}
    args.out.parent.mkdir(parents=True,exist_ok=True);args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')

if __name__=='__main__':main()
