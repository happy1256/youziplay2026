"""An explicit, empty-by-default attendance sandbox, not a second face store.

Only operator-selected identity IDs/names are copied through a read-only source
connection. No face templates, photos, recognition events or fabricated history
are copied. Existing demo registers survive application restarts.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

from .attendance import AttendanceRepository,timestamp


def _source_connection(path):
    path=Path(path).resolve(strict=True)
    connection=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)
    connection.row_factory=sqlite3.Row
    connection.execute('PRAGMA query_only=ON')
    return connection


def _assert_demo(connection):
    try:row=connection.execute("SELECT value FROM attendance_demo_metadata WHERE key='mode'").fetchone()
    except sqlite3.Error:raise ValueError('目标不是演示考勤库，拒绝写入') from None
    if row is None or row[0]!='demo':raise ValueError('目标不是演示考勤库，拒绝写入')


def prepare_demo_repository(source_database,demo_database,export_dir,owner_ids=()):
    """Create/open the sandbox; an omitted selection imports no people."""
    source=Path(source_database).resolve(strict=True);target=Path(demo_database).resolve()
    if source==target or (target.exists() and target.samefile(source)):
        raise ValueError('演示考勤库必须与正式数据库分开')
    # Probe the source read-only before creating any target directory/file.
    with closing(_source_connection(source)) as db:db.execute('SELECT owner_id,name FROM owners LIMIT 0')
    if target.exists():
        with closing(_source_connection(target)) as db:_assert_demo(db)
    else:
        target.parent.mkdir(parents=True,exist_ok=True)
        # Exclusive creation prevents accidentally adopting another database
        # that appeared after the existence check.
        with target.open('xb'):pass
        with closing(sqlite3.connect(target,timeout=2)) as db:
            with db:
                db.execute('CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT NOT NULL)')
                db.execute('CREATE TABLE attendance_demo_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                db.executemany('INSERT INTO attendance_demo_metadata(key,value) VALUES(?,?)',
                    [('mode','demo'),('schema_version','1'),('created_at',timestamp())])
    repository=AttendanceRepository(target,export_dir)
    repository.mode='demo';repository.source_database=source
    selection=tuple(owner_ids)
    if selection:import_demo_owners(repository,source,selection)
    return repository


def import_demo_owners(repository,source_database,owner_ids):
    """Import one explicit selection atomically; never mutate the source."""
    if getattr(repository,'mode','formal')!='demo':raise ValueError('人员导入只适用于演示考勤库')
    source=Path(source_database).resolve(strict=True)
    if source==repository.path.resolve() or repository.path.samefile(source):
        raise ValueError('演示考勤库必须与正式数据库分开')
    if isinstance(owner_ids,(str,bytes)):raise ValueError('请明确选择参与演示的人员编号')
    ids=tuple(dict.fromkeys(str(value) for value in owner_ids))
    if not ids or len(ids)>10000 or any(not value or len(value)>200 for value in ids):
        raise ValueError('请选择1～10000位已同意参加演示的登记人员')
    people={}
    with closing(_source_connection(source)) as db:
        db.execute('BEGIN')
        for index in range(0,len(ids),400):
            batch=ids[index:index+400]
            for row in db.execute('SELECT owner_id,name FROM owners WHERE owner_id IN ('+','.join('?' for _ in batch)+')',batch):
                people[str(row['owner_id'])]=str(row['name'])
    if set(people)!=set(ids):raise ValueError('部分登记人员已不存在，请刷新后重新选择')
    with repository.connect() as db:
        db.execute('BEGIN IMMEDIATE');_assert_demo(db)
        db.executemany('''INSERT INTO owners(owner_id,name) VALUES(?,?)
            ON CONFLICT(owner_id) DO UPDATE SET name=excluded.name''',[(key,people[key]) for key in ids])
    return {'imported':len(ids),'mode':'demo','copied_fields':['owner_id','name']}
