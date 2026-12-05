"""Group rosters, explicit attendance sessions and confirmed-identity recording.

The original owners/events tables are preserved. Rosters and names are snapped
at session start, so later edits cannot rewrite a past attendance register.
"""
from contextlib import contextmanager
import csv
from datetime import datetime,timedelta
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

KINDS=('班级','寝室','其他')
STATUSES={'open':'进行中','closed':'已结束','interrupted':'已中断'}

def attendance_status(row):
    """A closed register is not evidence that an unmarked person was absent."""
    if row.get('seen_at'):
        late=int(row.get('late_minutes') or 0)
        return '迟到' if late and datetime.fromisoformat(row['seen_at'])>datetime.fromisoformat(row['started_at'])+timedelta(minutes=late) else '已到'
    confirmed=bool(row.get('absence_confirmed') or row.get('confirmed_at'))
    if confirmed and row.get('status')=='closed':return '确认缺勤'
    return {'open':'未签到（进行中）','closed':'待确认（已结束）','interrupted':'待确认（已中断）'}.get(row.get('status'),'待确认（状态未知）')

def timestamp():return datetime.now().isoformat(timespec='microseconds')

def _text(value,label,maximum=80):
    value=str(value or '').strip()
    if not value or len(value)>maximum or any(ord(c)<32 for c in value):raise ValueError(label+'不能为空、过长或包含控制字符')
    return value

def date_bounds(start,end):
    try:
        first=datetime.strptime(start,'%Y-%m-%d').date();last=datetime.strptime(end,'%Y-%m-%d').date()
    except (ValueError,TypeError):raise ValueError('日期格式应为 YYYY-MM-DD') from None
    if first>last or (last-first).days>366:raise ValueError('起止日期顺序不正确，单次查询最多367天')
    return first.isoformat(),last.isoformat()

def csv_cell(value):
    value='' if value is None else str(value)
    # CSV quoting alone does not prevent Excel from interpreting formulas.
    if value.lstrip().startswith(('=','+','-','@')) or value.startswith(('\t','\r','\n')):return "'"+value
    return value

class AttendanceRepository:
    def __init__(self,database,export_dir):
        self.path=Path(database);self.export_dir=Path(export_dir);self.mode='formal'
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS attendance_groups(
              id TEXT PRIMARY KEY,name TEXT NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('班级','寝室','其他')),
              location TEXT NOT NULL DEFAULT '',archived INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS attendance_group_label ON attendance_groups(kind,name,location) WHERE archived=0;
            CREATE TABLE IF NOT EXISTS attendance_members(
              group_id TEXT NOT NULL REFERENCES attendance_groups(id),owner_id TEXT NOT NULL REFERENCES owners(owner_id) ON DELETE CASCADE,
              PRIMARY KEY(group_id,owner_id));
            CREATE TABLE IF NOT EXISTS attendance_sessions(
              id TEXT PRIMARY KEY,group_id TEXT NOT NULL REFERENCES attendance_groups(id),group_name TEXT NOT NULL,
              kind TEXT NOT NULL,location TEXT NOT NULL,title TEXT NOT NULL,started_at TEXT NOT NULL,ended_at TEXT,
              status TEXT NOT NULL CHECK(status IN ('open','closed','interrupted')),late_minutes INTEGER NOT NULL DEFAULT 0);
            CREATE UNIQUE INDEX IF NOT EXISTS attendance_one_open_session ON attendance_sessions(status) WHERE status='open';
            CREATE INDEX IF NOT EXISTS attendance_session_time ON attendance_sessions(started_at);
            CREATE TABLE IF NOT EXISTS attendance_roster(
              session_id TEXT NOT NULL REFERENCES attendance_sessions(id),owner_id TEXT NOT NULL,name TEXT NOT NULL,
              PRIMARY KEY(session_id,owner_id));
            CREATE TABLE IF NOT EXISTS attendance_marks(
              session_id TEXT NOT NULL,owner_id TEXT NOT NULL,seen_at TEXT NOT NULL,score REAL NOT NULL CHECK(score BETWEEN 0 AND 1),
              PRIMARY KEY(session_id,owner_id),FOREIGN KEY(session_id,owner_id) REFERENCES attendance_roster(session_id,owner_id));
            CREATE TABLE IF NOT EXISTS attendance_absence_confirmations(
              session_id TEXT NOT NULL,owner_id TEXT NOT NULL,confirmed_at TEXT NOT NULL,note TEXT NOT NULL DEFAULT '',
              PRIMARY KEY(session_id,owner_id),FOREIGN KEY(session_id,owner_id) REFERENCES attendance_roster(session_id,owner_id));
            CREATE TABLE IF NOT EXISTS attendance_absence_reviews(
              id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT NOT NULL,owner_id TEXT NOT NULL,
              action TEXT NOT NULL CHECK(action IN ('confirm','revoke')),reviewed_at TEXT NOT NULL,note TEXT NOT NULL DEFAULT '',
              FOREIGN KEY(session_id,owner_id) REFERENCES attendance_roster(session_id,owner_id));
            ''')

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path,timeout=2);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON');db.execute('PRAGMA busy_timeout=2000')
            with db:yield db
        finally:db.close()

    def groups(self,archived=False):
        with self.connect() as db:
            return [dict(r) for r in db.execute('''SELECT g.*,COUNT(o.owner_id) AS members FROM attendance_groups g
                LEFT JOIN attendance_members m ON m.group_id=g.id LEFT JOIN owners o ON o.owner_id=m.owner_id
                WHERE (? OR g.archived=0) GROUP BY g.id ORDER BY g.kind,g.name,g.location''',(int(archived),))]

    def people(self):
        """Minimal member directory; never return templates or contact fields."""
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT owner_id,name FROM owners ORDER BY name,owner_id')]

    def save_group(self,name,kind,location='',group_id=None,members=None):
        name=_text(name,'分组名称');location=str(location or '').strip()
        if kind not in KINDS:raise ValueError('分组类型应为班级、寝室或其他')
        if len(location)>80 or any(ord(c)<32 for c in location):raise ValueError('位置不合法')
        group_id=group_id or uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM attendance_groups WHERE name=? AND kind=? AND location=? AND archived=0 AND id!=?',(name,kind,location,group_id)).fetchone():
                raise ValueError('该类型、名称和位置的分组已存在')
            if db.execute('SELECT 1 FROM attendance_groups WHERE id=?',(group_id,)).fetchone():
                if db.execute('UPDATE attendance_groups SET name=?,kind=?,location=? WHERE id=? AND archived=0',
                              (name,kind,location,group_id)).rowcount!=1:raise ValueError('分组已停用')
            else:db.execute('INSERT INTO attendance_groups(id,name,kind,location,created_at) VALUES(?,?,?,?,?)',
                            (group_id,name,kind,location,timestamp()))
            if members is not None:self._replace_members(db,group_id,members)
        return group_id

    def members(self,group_id):
        with self.connect() as db:return {row[0] for row in db.execute('SELECT owner_id FROM attendance_members WHERE group_id=?',(group_id,))}

    def set_members(self,group_id,owner_ids):
        ids=tuple(dict.fromkeys(str(v) for v in owner_ids))
        if len(ids)>10000:raise ValueError('单组成员过多')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM attendance_groups WHERE id=? AND archived=0',(group_id,)).fetchone():raise ValueError('分组不存在或已停用')
            self._replace_members(db,group_id,ids)

    @staticmethod
    def _replace_members(db,group_id,owner_ids):
        ids=tuple(dict.fromkeys(str(v) for v in owner_ids))
        if len(ids)>10000:raise ValueError('单组成员过多')
        for owner in ids:
            if not db.execute('SELECT 1 FROM owners WHERE owner_id=?',(owner,)).fetchone():raise ValueError('部分住户已被删除，请重新加载成员列表')
        db.execute('DELETE FROM attendance_members WHERE group_id=?',(group_id,))
        db.executemany('INSERT INTO attendance_members(group_id,owner_id) VALUES(?,?)',[(group_id,owner) for owner in ids])

    def archive_group(self,group_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM attendance_sessions WHERE group_id=? AND status='open'",(group_id,)).fetchone():raise ValueError('请先结束该分组的考勤')
            if db.execute('UPDATE attendance_groups SET archived=1 WHERE id=? AND archived=0',(group_id,)).rowcount!=1:raise ValueError('分组不存在或已停用')

    def start_session(self,group_id,title='',late_minutes=0):
        if isinstance(late_minutes,bool) or not isinstance(late_minutes,int) or not 0<=late_minutes<=240:raise ValueError('迟到阈值应为0～240分钟，0表示不区分迟到')
        session_id=uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM attendance_sessions WHERE status='open'").fetchone():raise ValueError('已有进行中的考勤，请先结束，避免跨场景误签到')
            group=db.execute('SELECT * FROM attendance_groups WHERE id=? AND archived=0',(group_id,)).fetchone()
            if not group:raise ValueError('请先选择有效分组')
            members=db.execute('SELECT o.owner_id,o.name FROM attendance_members m JOIN owners o ON o.owner_id=m.owner_id WHERE m.group_id=?',(group_id,)).fetchall()
            if not members:raise ValueError('该分组没有成员，请先设置成员')
            now=timestamp()
            title=_text(title or ('查寝' if group['kind']=='寝室' else '考勤')+' '+now[:16],'场次名称',120)
            db.execute('INSERT INTO attendance_sessions(id,group_id,group_name,kind,location,title,started_at,status,late_minutes) VALUES(?,?,?,?,?,?,?,\'open\',?)',
                (session_id,group_id,group['name'],group['kind'],group['location'],title,now,late_minutes))
            db.executemany('INSERT INTO attendance_roster(session_id,owner_id,name) VALUES(?,?,?)',[(session_id,r['owner_id'],r['name']) for r in members])
        return session_id

    def end_session(self,session_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("UPDATE attendance_sessions SET status='closed',ended_at=? WHERE id=? AND status='open'",(timestamp(),session_id)).rowcount!=1:
                raise ValueError('所选场次已结束或已中断')

    def interrupt_open(self,started_before=None,session_id=None):
        """Recover only old sessions, or stop one session owned by this run.

        A delayed recovery/cleanup must never close a newer classroom session.
        The no-argument form remains available for explicit administrative use.
        """
        where=["status='open'"];args=[timestamp()]
        if started_before is not None:where.append('started_at<=?');args.append(started_before)
        if session_id is not None:where.append('id=?');args.append(session_id)
        with self.connect() as db:
            return db.execute("UPDATE attendance_sessions SET status='interrupted',ended_at=? WHERE "+' AND '.join(where),args).rowcount

    def active(self):
        with self.connect() as db:
            row=db.execute("SELECT * FROM attendance_sessions WHERE status='open'").fetchone()
            if row is None:return None,set()
            session=dict(row);session['member_ids']=[r[0] for r in db.execute('SELECT owner_id FROM attendance_roster WHERE session_id=?',(row['id'],))]
            return session,{r[0] for r in db.execute('SELECT owner_id FROM attendance_marks WHERE session_id=?',(row['id'],))}

    def mark(self,session_id,owner_id,score,seen_at):
        if not math.isfinite(float(score)) or not 0<=float(score)<=1:raise ValueError('识别分数无效')
        try:
            observed=datetime.fromisoformat(seen_at)
            if observed.tzinfo is not None:observed=observed.astimezone().replace(tzinfo=None)
            seen_at=observed.isoformat(timespec='microseconds')
        except (ValueError,TypeError):raise ValueError('识别时间无效') from None
        with self.connect() as db:
            # SQLite enforces both session status/time and roster membership in
            # the same transaction; an end-session race cannot insert late data.
            cursor=db.execute('''INSERT OR IGNORE INTO attendance_marks(session_id,owner_id,seen_at,score)
                SELECT s.id,r.owner_id,?,? FROM attendance_sessions s JOIN attendance_roster r ON r.session_id=s.id
                WHERE s.id=? AND r.owner_id=? AND s.status='open' AND s.started_at<=?''',
                (seen_at,float(score),session_id,str(owner_id),seen_at))
            return cursor.rowcount==1

    def confirm_absence(self,session_id,owner_id,note=''):
        """Explicit operator review, scoped to one closed register snapshot."""
        note=str(note or '').strip()
        if len(note)>200 or any(ord(c)<32 for c in note):raise ValueError('确认说明过长或包含控制字符')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('''SELECT s.status,m.owner_id AS marked FROM attendance_sessions s
                JOIN attendance_roster r ON r.session_id=s.id
                LEFT JOIN attendance_marks m ON m.session_id=r.session_id AND m.owner_id=r.owner_id
                WHERE s.id=? AND r.owner_id=?''',(session_id,str(owner_id))).fetchone()
            if row is None:raise ValueError('人员不在所选场次名单内')
            if row['status']!='closed':raise ValueError('请先正常结束场次，再人工确认缺勤；中断场次不能直接判缺勤')
            if row['marked'] is not None:raise ValueError('该人员已有签到记录，不能确认缺勤')
            now=timestamp()
            changed=db.execute('INSERT OR IGNORE INTO attendance_absence_confirmations(session_id,owner_id,confirmed_at,note) VALUES(?,?,?,?)',
                (session_id,str(owner_id),now,note)).rowcount==1
            if changed:db.execute('INSERT INTO attendance_absence_reviews(session_id,owner_id,action,reviewed_at,note) VALUES(?,?,?,?,?)',
                (session_id,str(owner_id),'confirm',now,note))
            return changed

    def revoke_absence(self,session_id,owner_id,note=''):
        """Withdraw a conclusion without creating a fictitious sign-in."""
        note=str(note or '').strip()
        if len(note)>200 or any(ord(c)<32 for c in note):raise ValueError('撤销说明过长或包含控制字符')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed=db.execute('DELETE FROM attendance_absence_confirmations WHERE session_id=? AND owner_id=?',
                (session_id,str(owner_id))).rowcount==1
            if changed:db.execute('INSERT INTO attendance_absence_reviews(session_id,owner_id,action,reviewed_at,note) VALUES(?,?,?,?,?)',
                (session_id,str(owner_id),'revoke',timestamp(),note))
            return changed

    def sessions(self,group_id=None,start=None,end=None):
        where=[];args=[]
        if group_id:where.append('s.group_id=?');args.append(group_id)
        if start or end:
            start,end=date_bounds(start,end);where.append('substr(s.started_at,1,10) BETWEEN ? AND ?');args.extend([start,end])
        sql='''SELECT s.*,COUNT(r.owner_id) AS total,COUNT(m.owner_id) AS present,
            SUM(CASE WHEN m.owner_id IS NULL AND c.owner_id IS NOT NULL AND s.status='closed' THEN 1 ELSE 0 END) AS confirmed_absent,
            SUM(CASE WHEN r.owner_id IS NOT NULL AND m.owner_id IS NULL AND (c.owner_id IS NULL OR s.status!='closed') THEN 1 ELSE 0 END) AS pending
            FROM attendance_sessions s
            LEFT JOIN attendance_roster r ON r.session_id=s.id LEFT JOIN attendance_marks m ON m.session_id=r.session_id AND m.owner_id=r.owner_id
            LEFT JOIN attendance_absence_confirmations c ON c.session_id=r.session_id AND c.owner_id=r.owner_id'''
        if where:sql+=' WHERE '+' AND '.join(where)
        sql+=' GROUP BY s.id ORDER BY s.started_at DESC LIMIT 200'
        with self.connect() as db:return [dict(r) for r in db.execute(sql,args)]

    @staticmethod
    def _attendance_status(row):
        return attendance_status(row)

    def rows(self,group_id=None,start=None,end=None,session_id=None):
        where=[];args=[]
        if session_id:where.append('s.id=?');args.append(session_id)
        if group_id:where.append('s.group_id=?');args.append(group_id)
        if start or end:
            start,end=date_bounds(start,end);where.append('substr(s.started_at,1,10) BETWEEN ? AND ?');args.extend([start,end])
        sql='''SELECT s.id AS session_id,s.group_name,s.kind,s.location,s.title,s.started_at,s.ended_at,s.status,s.late_minutes,
            r.owner_id,r.name,m.seen_at,m.score,c.confirmed_at,COALESCE(c.note,'') AS confirmation_note
            FROM attendance_sessions s JOIN attendance_roster r ON r.session_id=s.id
            LEFT JOIN attendance_marks m ON m.session_id=r.session_id AND m.owner_id=r.owner_id
            LEFT JOIN attendance_absence_confirmations c ON c.session_id=r.session_id AND c.owner_id=r.owner_id'''
        if where:sql+=' WHERE '+' AND '.join(where)
        sql+=' ORDER BY s.started_at DESC,r.owner_id LIMIT 100001'
        with self.connect() as db:rows=[dict(r) for r in db.execute(sql,args)]
        if len(rows)>100000:raise ValueError('记录过多，请缩小日期或分组范围')
        for row in rows:
            row['absence_confirmed']=bool(row['confirmed_at']) and row['status']=='closed' and not row['seen_at']
            row['attendance_code']='present' if row['seen_at'] else ('absent' if row['absence_confirmed'] else 'pending')
            row['attendance_status']=self._attendance_status(row)
        return rows

    def summary(self,group_id,start,end):
        rows=self.rows(group_id,start,end)
        return dict(sessions=len({r['session_id'] for r in rows}),total=len(rows),present=sum(bool(r['seen_at']) for r in rows),
                    absent=sum(r['attendance_code']=='absent' for r in rows),pending=sum(r['attendance_code']=='pending' for r in rows))

    def export(self,group_id=None,start=None,end=None,session_id=None):
        rows=self.rows(group_id,start,end,session_id)
        if not rows:raise ValueError('所选范围没有考勤场次，未生成空报表')
        self.export_dir.mkdir(parents=True,exist_ok=True)
        label=rows[0]['group_name'] if group_id or session_id else '全部分组'
        label=re.sub(r'[\\/:*?"<>|\x00-\x1f]','_',label)[:40]
        path=self.export_dir/(label+'_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:8]+'.csv')
        descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(descriptor,'w',encoding='utf-8-sig',newline='') as stream:
                writer=csv.writer(stream);writer.writerow(['分组','类型','位置/寝室号','考勤场次','开始时间','结束时间','场次状态','人员编号','姓名','考勤结果','首次签到时间','识别相似度'])
                for r in rows:writer.writerow([csv_cell(v) for v in [r['group_name'],r['kind'],r['location'],r['title'],r['started_at'],r['ended_at'],
                    STATUSES[r['status']],r['owner_id'],r['name'],r['attendance_status'],r['seen_at'],('%.3f'%r['score']) if r['score'] is not None else '']])
                stream.flush();os.fsync(stream.fileno())
        except BaseException:path.unlink(missing_ok=True);raise
        return dict(path=str(path.resolve()),rows=len(rows),sessions=len({r['session_id'] for r in rows}))

class AttendanceService:
    """Observe the latest confirmed result, never queue old frames or infer IDs."""
    def __init__(self,repository,vision,on_error=None):
        self.repository=repository;self.vision=vision;self.on_error=on_error or (lambda _:None)
        self._stop=threading.Event();self._wake=threading.Event();self._lock=threading.Lock()
        self._revision=0;self._error='';self._active=None;self._thread=None;self._seen=set()
        self._recovered=False;self._recovery_before=None;self._stop_target_id=None

    def start(self):
        if self._thread and self._thread.is_alive():return
        # Capture before spawning the worker: a recovery retry can finish much
        # later, after the operator has already created a new session.
        self._recovery_before=datetime.now().isoformat(timespec='microseconds')
        with self._lock:
            self._recovered=False;self._active=None;self._stop_target_id=None
        self._stop.clear();self._thread=threading.Thread(target=self._run,name='attendance',daemon=True);self._thread.start()

    def refresh(self):
        with self._lock:self._revision+=1
        self._wake.set()

    def snapshot(self):
        with self._lock:return dict(revision=self._revision,error=self._error,active=dict(self._active) if self._active else None,ready=self._recovered and not self._stop.is_set(),mode=getattr(self.repository,'mode','formal'))

    def _set_error(self,message):
        with self._lock:
            if message!=self._error:self._revision+=1
            self._error=message

    def _notify(self,message):
        # UI/log callbacks are observers; an observer failure cannot terminate
        # the attendance worker or prevent its next database retry.
        try:self.on_error(message)
        except Exception:pass

    def observe(self,session,entries,age_ms,stale,now=None):
        if self._stop.is_set() or not session or stale or not math.isfinite(age_ms) or not 0<=age_ms<=300:return 0
        observed=(now or datetime.now())-timedelta(milliseconds=age_ms);seen_at=observed.isoformat(timespec='milliseconds')
        marked=0
        for entry in entries:
            if self._stop.is_set():break
            owner=str(getattr(entry,'owner_id','') or '')
            if 'member_ids' in session and owner not in session['member_ids']:continue
            if not owner or owner in self._seen or not getattr(entry,'is_owner',False) or not getattr(entry,'recognized',False):continue
            if getattr(entry,'dense_state','owner')!='owner':continue
            if self.repository.mark(session['id'],owner,float(entry.score),seen_at):self._seen.add(owner);marked+=1
        if marked:self.refresh()
        return marked

    def _run(self):
        from core.scheduling import set_current_thread_nice
        set_current_thread_nice(6);last_context=0.;last_error=0.
        try:
            while not self._stop.is_set():
                if not self._recovered:
                    try:
                        interrupted=self.repository.interrupt_open(started_before=self._recovery_before)
                    except Exception as exc:
                        self._set_error('考勤恢复未完成，自动签到已暂停：'+str(exc))
                        if time.monotonic()-last_error>30:self._notify(self._error);last_error=time.monotonic()
                        self._stop.wait(.25);continue
                    if self._stop.is_set():break
                    with self._lock:self._recovered=True;self._error='';self._revision+=1
                    if interrupted:self._notify('上次未结束的考勤已标记为中断，请重新开始本次考勤')
                try:
                    if self._wake.is_set() or time.monotonic()-last_context>2:
                        self._wake.clear();session,seen=self.repository.active();last_context=time.monotonic();self._seen=seen
                        if self._stop.is_set():break
                        with self._lock:
                            if (session or {}).get('id')!=(self._active or {}).get('id') or self._error:self._revision+=1
                            self._active=session;self._error=''
                    else:session=self._active
                    if session and not self._stop.is_set():
                        entries,age,stale=self.vision.latest_detections()
                        self.observe(session,entries,age,stale)
                except Exception as exc:
                    self._set_error('考勤服务：'+str(exc))
                    if time.monotonic()-last_error>30:self._notify(self._error);last_error=time.monotonic()
                self._stop.wait(.25)
        finally:
            # stop() revokes this exact session before its bounded join. A slow
            # SQL call may return later; it cannot claim/interfere with a newer
            # session that the UI or another service has started in the meantime.
            target=self._stop_target_id
            if target is not None:
                try:self.repository.interrupt_open(session_id=target)
                except Exception:pass

    def stop(self):
        with self._lock:
            if not self._stop.is_set():self._stop_target_id=(self._active or {}).get('id')
            self._stop.set();self._active=None;self._revision+=1
        self._wake.set()
        if self._thread:self._thread.join(timeout=.3)
