"""Internal read-only live business summary, never a web/UI dataset or LLM tool.

Each answer reads one SQLite snapshot. SQL identifiers are fixed here; user
language selects a metric and a bounded period, never SQL text. No resident
name, phone number, embedding, image or dialogue content leaves this service.
"""
from contextlib import closing
from datetime import datetime,timedelta
from pathlib import Path
import re,sqlite3,time


class SummaryUnavailable(RuntimeError):pass


def read_summary(path,retention_days=30,weapon_retention_days=30,days=None,calendar=None,now=None):
    now=now or datetime.now();path=Path(path)
    if not path.is_file():raise SummaryUnavailable('数据库文件不存在')
    keep=max(1,int(retention_days));weapon_keep=max(1,int(weapon_retention_days))
    requested=max(1,min(365,int(days))) if days is not None else None
    start=None;end=now;label='库内现有'
    if calendar in ('today','yesterday'):
        start=now.replace(hour=0,minute=0,second=0,microsecond=0)
        if calendar=='yesterday':start-=timedelta(days=1)
        end=start+timedelta(days=1);label='今天' if calendar=='today' else '昨天'
    elif requested is not None:
        start=now-timedelta(days=requested);label='近%d天'%requested
    began=time.monotonic()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'owners','events','strangers'}.issubset(tables):raise SummaryUnavailable('业务数据表不完整')
            def count(table):return int(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0])
            counts={name:count(name) for name in ('owners','strangers','events','dialog_history','memories') if name in tables}
            columns={r[1] for r in db.execute('PRAGMA table_info(owners)')}
            profile={}
            if 'photo_path' in columns:
                profile['with_photo']=int(db.execute("SELECT COUNT(*) FROM owners WHERE COALESCE(photo_path,'')<>''").fetchone()[0])
            if 'dense_embedding' in columns:
                profile['with_dense_feature']=int(db.execute('SELECT COUNT(*) FROM owners WHERE length(dense_embedding)=512').fetchone()[0])
            kinds={r['kind']:int(r['n']) for r in db.execute('SELECT kind,COUNT(*) n FROM events GROUP BY kind')}
            latest={}
            for table,column in (('owners','updated_at'),('events','event_time'),('dialog_history','event_time'),('memories','event_time')):
                if table in tables:latest[table]=db.execute('SELECT MAX('+column+') FROM '+table).fetchone()[0]
            # Count rows and already-labelled identities; never infer people
            # from the number of face detections or multi-angle templates.
            marked=int(db.execute("SELECT COUNT(*) FROM strangers WHERE description LIKE '%可疑%' OR lower(description) LIKE '%suspicious%'").fetchone()[0])
            event_start=max(start or now-timedelta(days=keep),now-timedelta(days=keep))
            weapon_start=max(start or now-timedelta(days=weapon_keep),now-timedelta(days=weapon_keep))
            args=(event_start.isoformat(),end.isoformat(),weapon_start.isoformat(),end.isoformat())
            rows=db.execute("""SELECT kind,COUNT(*) n,COUNT(DISTINCT NULLIF(stranger_id,'')) people
                FROM events WHERE
                (kind NOT IN ('weapon','weapon_review') AND event_time>=? AND event_time<?)
                OR (kind IN ('weapon','weapon_review') AND event_time>=? AND event_time<?)
                GROUP BY kind""",args).fetchall()
            period_kinds={r['kind']:int(r['n']) for r in rows}
            person_ids={r[0] for r in db.execute("""SELECT DISTINCT stranger_id FROM events
                WHERE kind IN ('stranger','unrecognized') AND COALESCE(stranger_id,'')<>''
                AND event_time>=? AND event_time<?""",args[:2])}
            unmerged=int(db.execute("""SELECT COUNT(*) FROM events WHERE kind IN ('stranger','unrecognized')
                AND COALESCE(stranger_id,'')='' AND event_time>=? AND event_time<?""",args[:2]).fetchone()[0])
            suspicious_ids={r[0] for r in db.execute("""SELECT stranger_id FROM strangers
                WHERE (description LIKE '%可疑%' OR lower(description) LIKE '%suspicious%')
                AND COALESCE(last_seen,created_at)>=? AND COALESCE(last_seen,created_at)<?""",args[:2])}
            suspicious_ids.update(r[0] for r in db.execute("""SELECT DISTINCT stranger_id FROM events
                WHERE kind IN ('suspicious','suspect') AND COALESCE(stranger_id,'')<>''
                AND event_time>=? AND event_time<?""",args[:2]))
            daily=[dict(row) for row in db.execute("""SELECT substr(event_time,1,10) day,kind,COUNT(*) count
                FROM events WHERE event_time>=? AND event_time<? GROUP BY day,kind ORDER BY day DESC,kind""",
                ((now-timedelta(days=max(keep,weapon_keep))).isoformat(),now.isoformat()))]
            new_residents=None
            period_counts={}
            if start is not None:
                new_residents=int(db.execute('SELECT COUNT(*) FROM owners WHERE created_at>=? AND created_at<?',
                    (start.isoformat(),end.isoformat())).fetchone()[0])
                for table in ('dialog_history','memories'):
                    if table in tables:period_counts[table]=int(db.execute('SELECT COUNT(*) FROM '+table+
                        ' WHERE event_time>=? AND event_time<?',args[:2]).fetchone()[0])
            result={'read_at':now.isoformat(timespec='seconds'),'origin':'live_sqlite_read_transaction',
                'counts':counts,'resident_profiles':profile,'events_by_kind':kinds,'latest_updates':latest,
                'marked_suspicious_profiles':marked,'daily_events':daily,
                'retention':{'records_days':keep,'weapons_days':weapon_keep},
                'period':{'label':label,'explicit':start is not None,'new_residents_in_current_profiles':new_residents,
                    'events_by_kind':period_kinds,'counts':period_counts,'stranger_people':len(person_ids),
                    'suspicious_people':len(suspicious_ids),'unmerged_stranger_events':unmerged,
                    'records_days':min(requested or keep,keep),'weapons_days':min(requested or weapon_keep,weapon_keep),
                    'requested_days':requested}}
            db.rollback()
    except (sqlite3.Error,OSError,ValueError) as exc:raise SummaryUnavailable('数据库暂时无法读取') from exc
    result['query_ms']=round((time.monotonic()-began)*1000,2)
    return result


def query_intent(text,previous=None):
    value=re.sub(r'[\s，。！？,!?]','',text).lower()
    if re.search(r'用户|用戶|住户|居民|人数',value):value=value.replace('登机','登记').replace('用戶','用户')
    if previous and re.fullmatch(r'(?:那|那么)?(?:现在呢|目前呢|今天呢|昨天呢|最近[一二三四五六七八九十\d]+天呢|再查一下|重新查一下|刷新一下|再统计一下)',value):
        return previous
    if re.search(r'howmany.*(?:registered|residents?|users?)|registered.*(?:count|number)',value):return 'residents'
    asks=bool(re.search(r'多少|几人|几位|几个|几条|几名|几次|几天|多久|数量|人数|总数|统计|汇总|总结|查询|查看|读取|查一下|有哪些|有谁|是谁|名单|姓名|电话|没有|有没有',value))
    internal=bool(re.search(r'后台|后端|数据库|本机|本地|咱们|我们|目前|当前|现在|系统|今天|昨天|最近|登记|注册|录入|已采集',value))
    if not asks:return None
    if re.search(r'陌生',value) and re.search(r'可疑',value):return 'security'
    scoped=bool(re.search(r'数量|人数|总数|有多少|有几|几个住户|几名住户|几位住户',value)) and not re.search(r'全国|全球|中国|世界|地球',value)
    resident_subject=bool(re.search(r'住户|居民|用户|人脸|人员',value) or
        (re.search(r'登记|注册|录入|采集',value) and re.search(r'多少|几人|几个|几名|几位|人数|数量',value)))
    if resident_subject and (internal or scoped):
        if re.search(r'姓名|名单|电话|有谁|是谁',value):return 'details'
        if re.search(r'模板|特征|照片',value):return 'profiles'
        if not re.search(r'陌生|可疑|识别记录|识别历史|事件',value):return 'residents'
    if re.search(r'保存|保留|留存',value) and re.search(r'多久|多少天|几天|期限|时间',value):return 'retention'
    if internal or re.search(r'记录|告警|报警|事件',value):
        if re.search(r'待复查|复查|待审核',value):return 'reviews'
        if re.search(r'武器|枪|刀具|风险|告警|报警',value) and not re.search(r'怎么办|如何处理',value):return 'weapons'
        if re.search(r'陌生',value):return 'strangers'
        if re.search(r'可疑',value):return 'suspicious'
        if re.search(r'对话|聊天|会话',value):return 'dialogues'
        if re.search(r'记忆',value):return 'memories'
        if re.search(r'识别|通行|事件|历史|记录',value):return 'events'
        if re.search(r'后台|后端|数据库',value):return 'overview'
    return None


def period_args(text):
    if '昨天' in text:return {'calendar':'yesterday'}
    if '今天' in text or re.search(r'\btoday\b',text,re.I):return {'calendar':'today'}
    m=re.search(r'(?:近|过去|最近)\s*([一二两三四五六七八九十\d]+)\s*天',text)
    if m:
        raw=m[1];digit={'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9}
        if raw.isdigit():number=int(raw)
        elif '十' in raw:
            a,b=raw.split('十',1);number=(digit.get(a,1)*10)+digit.get(b,0)
        else:number=digit.get(raw,1)
        return {'days':max(1,min(365,number))}
    if re.search(r'近一周|最近一周|过去一周',text):return {'days':7}
    if re.search(r'近一个月|最近一个月|过去一个月',text):return {'days':30}
    return {}


def voice_demo_summary(path, intent, person='', now=None):
    """Read the five fixed voice-demo queries from the live SQLite database.

    The intent and person name are selected by code; user text never becomes SQL.
    """
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    morning_end = start.replace(hour=12)
    end = now + timedelta(microseconds=1)
    path = Path(path)
    if not path.is_file():
        raise SummaryUnavailable('数据库文件不存在')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {'owners', 'events'}
            if not required.issubset(tables):
                raise SummaryUnavailable('业务数据表不完整')
            iso_start, iso_end = start.isoformat(), end.isoformat()
            if intent == 'passage':
                row = db.execute("SELECT COUNT(*) FROM events WHERE kind='owner' AND event_time>=? AND event_time<?",
                                 (iso_start, iso_end)).fetchone()
                return {'count': int(row[0])}
            if intent == 'strangers_today':
                ids = {row[0] for row in db.execute("""SELECT DISTINCT stranger_id FROM events
                    WHERE kind IN ('stranger','unrecognized') AND COALESCE(stranger_id,'')<>''
                    AND event_time>=? AND event_time<?""", (iso_start, iso_end))}
                if 'strangers' in tables:
                    ids.update(row[0] for row in db.execute("""SELECT stranger_id FROM strangers
                        WHERE COALESCE(last_seen,created_at)>=? AND COALESCE(last_seen,created_at)<?""",
                        (iso_start, iso_end)))
                # Unlinked detections have no reliable identity for deduplication;
                # never present event count as a count of distinct people.
                return {'count': len(ids), 'archived': len(ids)}
            if intent == 'person_morning':
                row = db.execute("""SELECT event_time FROM events
                    WHERE kind='owner' AND event_time>=? AND event_time<?
                    AND (name=? OR name LIKE ? OR owner_id=?) ORDER BY event_time ASC LIMIT 1""",
                    (start.isoformat(), morning_end.isoformat(), person, '%'+person+'%', person)).fetchone()
                return {'event_time': row[0] if row else None}
            if intent == 'alerts_today':
                row = db.execute("""SELECT COUNT(*) FROM events
                    WHERE kind IN ('weapon','weapon_review','suspicious','suspect')
                    AND event_time>=? AND event_time<?""", (iso_start, iso_end)).fetchone()
                return {'count': int(row[0])}
            if intent == 'not_arrived':
                total = int(db.execute('SELECT COUNT(*) FROM owners').fetchone()[0])
                arrived = int(db.execute("""SELECT COUNT(DISTINCT owner_id) FROM events
                    WHERE kind='owner' AND owner_id IS NOT NULL AND event_time>=? AND event_time<?""",
                    (iso_start, iso_end)).fetchone()[0])
                return {'total': total, 'not_arrived': max(0, total-arrived)}
    except sqlite3.Error as exc:
        raise SummaryUnavailable('数据库暂时无法读取') from exc
    raise SummaryUnavailable('不支持的演示查询')


def answer_summary(intent,s):
    c=s['counts'];p=s['period'];k=p['events_by_kind'] if p['explicit'] else s['events_by_kind']
    prefix=p['label'] if p['explicit'] else '库内现有'
    suffix=''
    requested=p['requested_days']
    if requested:
        cap=p['weapons_days'] if intent in ('weapons','reviews') else p['records_days']
        if requested>cap:suffix='，仅统计保留的%d天记录'%cap
    if intent=='residents':
        if p['explicit']:return '现有登记档案中，%s新增%d人；当前共登记%d人。'%(prefix,p['new_residents_in_current_profiles'],c['owners'])
        return '目前数据库已登记%d名住户，按人员档案计数。'%c['owners']
    if intent=='profiles':
        d=s['resident_profiles'];return '已登记%d人，其中%d份档案有照片，%d份有128维特征；多角度模板不重复计人数。'%(c['owners'],d.get('with_photo',0),d.get('with_dense_feature',0))
    if intent=='events':return '%s识别与事件记录%d条%s。'%(prefix,sum(k.values()),suffix)
    if intent=='weapons':return '%s确认武器告警%d次，待复查%d次%s。'%(prefix,k.get('weapon',0),k.get('weapon_review',0),suffix)
    if intent=='reviews':return '%s待复查风险记录%d条，不属于已确认告警%s。'%(prefix,k.get('weapon_review',0),suffix)
    if intent=='strangers':
        if p['explicit']:return '%s陌生人记录%d次，已归并%d人，另有%d次未归并%s。'%(prefix,k.get('stranger',0)+k.get('unrecognized',0),p['stranger_people'],p['unmerged_stranger_events'],suffix)
        return '库内有%d份陌生人档案，相关识别记录%d次，档案人数和抓拍次数分别统计。'%(c['strangers'],k.get('stranger',0)+k.get('unrecognized',0))
    if intent=='suspicious':
        count=p['suspicious_people'] if p['explicit'] else s['marked_suspicious_profiles']
        return '%s有%d名明确标记为可疑的人员；陌生人不会自动视为可疑人员。'%(prefix,count)
    if intent=='security':
        people=p['stranger_people'] if p['explicit'] else c['strangers']
        suspicious=p['suspicious_people'] if p['explicit'] else s['marked_suspicious_profiles']
        return '%s归并的陌生人%d人，可疑人员%d人；陌生人不会自动视为可疑人员%s。'%(prefix,people,suspicious,suffix)
    if intent=='dialogues':return '%s对话消息%d条，用户提问和助手回答分别计一条，不代表用户人数。'%(prefix,(p['counts'] if p['explicit'] else c).get('dialog_history',0))
    if intent=='memories':return '%s记忆记录%d条。'%(prefix,(p['counts'] if p['explicit'] else c).get('memories',0))
    if intent=='retention':return '普通事件与对话保留%d天，武器及待复查事件保留%d天；登记档案按管理操作维护。'%(s['retention']['records_days'],s['retention']['weapons_days'])
    if intent=='details':return '姓名、电话等明细请在本地住户管理查看；我能实时查询人数、记录和风险统计。'
    if p['explicit']:
        return '当前登记%d人，%s事件%d条，其中武器告警%d次、待复查%d次，对话%d条。'%(c['owners'],prefix,sum(k.values()),k.get('weapon',0),k.get('weapon_review',0),p['counts'].get('dialog_history',0))
    return '当前登记%d人、陌生人档案%d份，事件%d条、武器告警%d次、待复查%d次，对话%d条、记忆%d条。'%(c['owners'],c['strangers'],c['events'],s['events_by_kind'].get('weapon',0),s['events_by_kind'].get('weapon_review',0),c.get('dialog_history',0),c.get('memories',0))
