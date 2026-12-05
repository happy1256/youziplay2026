"""Bounded business queries shared by local parsing and cloud tool calls.

Models select a typed operation; only this module constructs SQL. Reads use a
single read-only SQLite transaction. Identity features, image paths and phone
numbers are never returned. Attendance uses session roster snapshots rather
than interpreting missing face events as absence.
"""
from contextlib import contextmanager
from datetime import date, datetime, time as day_time, timedelta
from pathlib import Path
import re
import sqlite3
import time
import unicodedata


INTENTS = ('recognitions', 'strangers', 'alerts', 'attendance', 'person',
           'residents', 'groups', 'overview')
FIELDS = frozenset(('intent', 'start', 'end', 'calendar', 'days', 'person',
    'person_id', 'group', 'group_id', 'kind', 'location', 'session_id',
    'session_scope', 'compare_session_id', 'compare_session_scope',
    'list_status', 'compare_start', 'compare_end', 'compare_yesterday', 'export'))
MAX_DAYS = 31


class NeedsClarification(ValueError):
    pass


class NoBusinessData(ValueError):
    """A clear request without matching records, distinct from ambiguity."""
    pass


def _normal(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or ''))).casefold()


def _number(value):
    if value.isdigit(): return int(value)
    digits = dict(zip('一二三四五六七八九', range(1, 10))); digits['两'] = 2
    if value == '十': return 10
    if '十' in value:
        first, last = value.split('十', 1)
        return digits.get(first, 1) * 10 + digits.get(last, 0)
    return digits.get(value)


def _text(value, name, limit=100):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(name + '格式无效')
    return value.strip()


def _parse_dates(text, now):
    """Interpret calendar dates once; never let '昨天' fall into a today demo."""
    today = now.date()
    exact = re.findall(r'(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)', text)
    if exact:
        if len(exact) > 2: raise NeedsClarification('请指定一段起止日期，最多填写两个日期。')
        return {'start': exact[0], 'end': exact[-1]}
    relative = [word for word in ('今天', '昨天', '前天', '明天', '后天') if word in text]
    if len(relative) > 1: return None  # comparisons are split by parse_text first
    if relative:
        shift = {'今天': 0, '昨天': -1, '前天': -2, '明天': 1, '后天': 2}[relative[0]]
        day = (today + timedelta(days=shift)).isoformat()
        return {'start': day, 'end': day}
    match = re.search(r'(?:最近|近|过去)\s*([一二两三四五六七八九十\d]+)\s*天', text)
    if match:
        count = _number(match[1])
        if count is None or not 1 <= count <= MAX_DAYS:
            raise NeedsClarification('单次业务查询支持1至31天，请缩小日期范围。')
        return {'start': (today - timedelta(days=count - 1)).isoformat(), 'end': today.isoformat()}
    if re.search(r'最近一周|近一周|过去一周|本周|这周', text):
        first = today - timedelta(days=today.weekday()) if re.search(r'本周|这周', text) else today - timedelta(days=6)
        return {'start': first.isoformat(), 'end': today.isoformat()}
    if '上周' in text:
        last = today - timedelta(days=today.weekday() + 1)
        return {'start': (last - timedelta(days=6)).isoformat(), 'end': last.isoformat()}
    if re.search(r'最近一个月|近一个月|过去一个月', text):
        return {'start': (today - timedelta(days=29)).isoformat(), 'end': today.isoformat()}
    if re.search(r'本月|这个月', text):
        return {'start': today.replace(day=1).isoformat(), 'end': today.isoformat()}
    if re.search(r'今早|早上|上午', text): return {'calendar': 'morning'}
    # A session selector is not an incomplete "最近N天" date interval.
    # Strip only explicit selectors; genuine malformed date ranges still
    # reach clarification below (e.g. 最近三十天 beyond the supported range).
    date_text = re.sub(r'最近一场|最新一场|最近场次|最新场次|上一次|上一场|前一场|上场', '', text)
    if re.search(r'(?:近|过去|最近)(?:几天|多少天|[一二两三四五六七八九十\d])|去年|今年|上月|下月|\d+月\d+日', date_text):
        raise NeedsClarification('请用今天、昨天、最近几天或YYYY-MM-DD起止日期指定范围。')
    return {}


def parse_text(text, previous=None, now=None):
    """Parse clear business requests; None means this is ordinary conversation.

    The returned request is validated again by query(). The class's parse()
    additionally resolves catalog names anywhere in the sentence.
    """
    now = now or datetime.now()
    text = str(text or '').strip()
    if not text or len(text) > 2000: return None
    previous = dict(previous or {})
    value = re.sub(r'[\s，。！？,!?]', '', text)
    asks = bool(re.search(r'多少|几人|几名|几位|几个|几条|几次|什么|情况|有没有|有无|来过|出现过|识别过|到过|没来|没到|未到|未签到|没签到|缺勤|出勤|迟到|统计|查询|查一下|查一查|查查|查看|看看|比较|相比|对比|导出|报表|名单|有谁|哪些人|谁|来没来|来了没', value))
    export_follow = bool(re.fullmatch(r'(?:请|帮我|再|然后|把)?(?:刚才的|这个|这份|这些|查询的)?(?:名单|结果|表格)?(?:导出|导出来|导个表|生成表格)(?:吧|一下)?', value))
    session_follow = bool(re.search(r'^(?:那|那么|再|和|与|跟)?(?:上一场|上场|前一场|本场|这场|当前场次)', value) or (previous.get('intent') == 'attendance' and re.search(r'^(?:那|那么|再|和|与|跟)?上一次',value)))
    follow = bool(previous.get('intent') and (re.fullmatch(r'(?:那|那么|再|换成|改成)?(?:今天|昨天|前天|今天呢|昨天呢|前天呢|现在呢|再查一次|重新查一下|刷新一下|最近[一二两三四五六七八九十\d]+天呢?|近[一二两三四五六七八九十\d]+天呢?|导出|导个表|导出表格|导出来)', value)
        or re.search(r'那.{0,12}呢$|跟昨天比|和昨天比|再导|导个表', value) or export_follow or session_follow))
    if not asks and not follow: return None
    request = {k: v for k, v in previous.items() if k in FIELDS} if follow else {}
    preserve_morning = follow and request.get('calendar') == 'morning'
    request.pop('export', None)
    comparison_keys = ('compare_start', 'compare_end', 'compare_yesterday', 'compare_session_id', 'compare_session_scope')
    if not follow or (not export_follow and not re.search(r'再查一次|重新查一下|刷新一下', value)):
        for k in comparison_keys: request.pop(k, None)
    if re.search(r'(?:多少|几个|有哪些).*(?:分组|班级|寝室)|(?:分组|班级|寝室).*(?:多少|几个|有哪些)', value) and not re.search(r'签到|未到|没到|考勤场次', value):
        request['intent'] = 'groups'
    elif re.search(r'考勤|签到|查寝|到课|出勤|缺勤|迟到|没到|未到|谁没来|谁未到|谁没到|到齐|未签到|班|寝室|宿舍', value):
        request['intent'] = 'attendance'
    elif re.search(r'陌生|未识别', value): request['intent'] = 'strangers'
    elif re.search(r'异常|告警|报警|武器|待复查', value): request['intent'] = 'alerts'
    elif re.search(r'来过|出现过|识别过|来没来|来了没|到过', value) and not re.search(r'多少人|几人|多少名', value):
        request['intent'] = 'person'
    elif re.search(r'登记|注册|住户库|住户档案|采集了多少', value): request['intent'] = 'residents'
    elif re.search(r'刷脸|识别|通行|进门|记录|事件', value): request['intent'] = 'recognitions'
    elif re.search(r'分组|班级|寝室', value): request['intent'] = 'groups'
    elif re.search(r'数据库|后台', value): request['intent'] = 'overview'
    elif not follow: return None
    if re.search(r'确认缺勤|确认未到|已确认缺勤', value): request['list_status'] = 'absent'
    elif re.search(r'待确认|尚未确认', value): request['list_status'] = 'pending'
    elif re.search(r'没到|没来|未到|谁没来|未签到|没签到|缺勤', value): request['list_status'] = 'missing'
    elif re.search(r'已到|已签到|谁来了', value): request['list_status'] = 'present'
    comparison = re.search(r'(?:和|跟|与)(昨天|前天|今天)(?:相比|比|比较|对比)', text)
    main_text = text[:comparison.start()] if comparison else text
    dates = _parse_dates(main_text, now)
    if dates is None: raise NeedsClarification('请分别指定查询日期和比较日期。')
    if dates:
        for key in ('session_id', 'session_scope') + comparison_keys: request.pop(key, None)
        for key in ('start', 'end', 'calendar', 'days'): request.pop(key, None)
        request.update(dates)
        if preserve_morning: request['calendar'] = 'morning'
    elif not request.get('start') and not request.get('calendar') and not request.get('days'):
        request['calendar'] = 'today'
    if re.search(r'今早|今天早上|早上|上午', main_text): request['calendar'] = 'morning'
    if comparison:
        other = _parse_dates(comparison[1], now)
        request.update(compare_start=other['start'], compare_end=other['end'])
    session_comparison = re.search(r'(?:和|跟|与)(?:上一场|上场|前一场)(?:相比|比较|对比|比)', value) or (request.get('intent') == 'attendance' and re.search(r'(?:和|跟|与)上一次(?:相比|比较|对比|比)',value))
    if session_comparison:
        if previous.get('intent') == 'attendance' and not previous.get('session_id') and not re.search(r'本场|这场|当前场次',value):
            raise NeedsClarification('上一轮是日期范围查询，尚未选择单个场次；请先明确本场或场次编号，再与上一场比较。')
        request['intent'] = 'attendance'; request['compare_session_scope'] = 'previous'
        if not request.get('session_id'): request['session_scope'] = 'current'
    elif re.search(r'上一场|上场|前一场', value) or (request.get('intent') == 'attendance' and '上一次' in value):
        request['intent'] = 'attendance'; request['session_scope'] = 'previous'
    elif re.search(r'本场|这场|当前场次|当前考勤', value):
        request['intent'] = 'attendance'; request['session_scope'] = 'current'
        request.pop('session_id', None)
    elif re.search(r'最近一场|最新一场|最新场次|最近场次', value):
        request['intent'] = 'attendance'; request['session_scope'] = 'latest'
        request.pop('session_id', None)
    export_word = bool(re.search(r'导出|导出来|导个表|生成.{0,8}(?:报表|表格)', value))
    export_denied = bool(re.search(r'(?:不要|不用|无需|别|不必|禁止|不)(?:再|给我|帮我|自动)?(?:导出|导个表|导表|生成.{0,8}(?:报表|表格))', value))
    if export_word: request['export'] = not export_denied
    if re.search(r'全部分组|所有分组', value): request['group'] = '全部分组'
    elif re.search(r'班|寝室|宿舍', value):
        found = re.search(r'([A-Za-z0-9\u3400-\u9fff]{1,20}?(?:班|寝室|宿舍))', value)
        if found:
            group = found[1]
            group = re.sub(r'^(?:(?:帮我|请|我想|那|那么|换成|改成|查一下|查一查|查查|查看|看看|查询|统计|导出|今天|昨天|前天|现在|查|一下))+', '', group)
            request['group'] = group
            request.pop('group_id', None)
            if previous.get('group') and _normal(previous['group']) != _normal(group):
                request.pop('session_id', None)
                for key in comparison_keys: request.pop(key, None)
    if request.get('intent') == 'person' and not request.get('person_id'):
        match = re.search(r'(?:今天早上|昨天早上|前天早上|今早|今天|昨天|前天|早上|上午)?(.{1,30}?)(?:今天早上|昨天早上|今早|早上|上午)?(?:来过|出现过|识别过|来没来|来了没|到过)', value)
        if match:
            person = re.sub(r'^(?:(?:帮我|请|查一下|查一查|查查|查看|看看|查询|今天早上|昨天早上|前天早上|今天|昨天|前天|今早|早上|上午))+', '', match[1])
            person = re.sub(r'(?:今天早上|昨天早上|前天早上|今天|昨天|前天|今早|早上|上午)$', '', person)
            request['person'] = person
    return request


class BusinessQueries:
    def __init__(self, path, attendance_repository=None, clock=None, retention_days=30, detail_limit=50):
        self.path = Path(path)
        self.attendance_repository = attendance_repository
        self.clock = clock or datetime.now
        self.retention_days = max(1, int(retention_days))
        self.detail_limit = max(1, min(100, int(detail_limit)))

    def _query_path(self, intent=None):
        path = getattr(self.attendance_repository, 'path', None)
        return Path(path) if intent in ('attendance', 'groups') and isinstance(path, (str, Path)) else self.path

    @contextmanager
    def _connect(self, intent=None):
        path = self._query_path(intent)
        if not path.is_file(): raise ValueError('数据库文件不存在，未把读取失败当作零记录。')
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        deadline = time.monotonic() + 1.2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        try:
            db.execute('PRAGMA query_only=ON'); db.execute('BEGIN')
            yield db
        finally: db.close()

    @staticmethod
    def _tables(db):
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    @staticmethod
    def _require(db, *tables):
        if not set(tables).issubset(BusinessQueries._tables(db)):
            raise ValueError('所需业务数据表尚未就绪，未把读取失败当作零记录。')

    @staticmethod
    def _groups(db):
        if 'attendance_groups' not in BusinessQueries._tables(db): return []
        return [dict(r) for r in db.execute('SELECT id,name,kind,location,archived FROM attendance_groups ORDER BY archived,kind,name,location LIMIT 1001')]

    def parse(self, text, previous=None, current_person=None):
        """Use existing catalog labels to make name/word-order parsing reliable."""
        request = parse_text(text, previous, self.clock())
        refers_to_person = bool(re.search(r'刚才(?:识别到|看到|那个|那)?的人|刚刚(?:识别到|看到|那个|那)?的人|那个人|这个人|他(?:今天|昨天|前天|来过|出现|呢)|她(?:今天|昨天|前天|来过|出现|呢)', str(text)))
        if request is None and refers_to_person:
            request = dict(previous or {}, intent='person')
            request.update(_parse_dates(str(text), self.clock()) or {})
        if request is None: return None
        if refers_to_person:
            request['intent'] = 'person'
            candidate = current_person if isinstance(current_person, dict) else {}
            fresh = candidate.get('age_seconds', candidate.get('age', 0.))
            try: fresh = 0 <= float(fresh) <= 3.
            except (TypeError, ValueError): fresh = False
            if candidate.get('owner_id') and candidate.get('unique', True) is True and fresh:
                request['person_id'] = str(candidate['owner_id']); request.pop('person', None)
            elif (previous or {}).get('person_id') and not re.search(r'刚才|刚刚', str(text)):
                request['person_id'] = previous['person_id']; request.pop('person', None)
            else:
                request.pop('person', None); request.pop('person_id', None)
        with self._connect('attendance' if request.get('intent') in ('attendance', 'groups') else None) as db:
            if request.get('intent') == 'attendance' and request.get('group') != '全部分组':
                groups = self._groups(db)
                matches = [g for g in groups if g['name'] and _normal(g['name']) in _normal(text)]
                matches = [g for g in matches if not any(len(other['name']) > len(g['name']) and g['name'] in other['name'] for other in matches)]
                ids = {g['id'] for g in matches}
                if len(ids) == 1: request['group_id'] = matches[0]['id']; request['group'] = matches[0]['name']
                elif matches:
                    request['group'] = matches[0]['name']; request.pop('group_id', None)
            if request.get('intent') == 'person':
                self._require(db, 'owners')
                people = [dict(r) for r in db.execute('SELECT owner_id,name FROM owners LIMIT 10001')]
                matches = [p for p in people if p['name'] and _normal(p['name']) in _normal(text)]
                # Do not choose a short name contained by another full name.
                matches = [p for p in matches if not any(len(str(o['name'])) > len(str(p['name'])) and p['name'] in o['name'] for o in matches)]
                if len(matches) == 1:
                    request['person'] = matches[0]['name']; request['person_id'] = matches[0]['owner_id']
        return request

    def _validate(self, request):
        if not isinstance(request, dict) or set(request) - FIELDS: raise ValueError('业务查询参数不受支持')
        req = dict(request)
        if req.get('intent') not in INTENTS: raise ValueError('业务查询类型不受支持')
        for name in FIELDS - {'days', 'export', 'compare_yesterday'}:
            if name in req: req[name] = _text(req[name], name)
        for name in ('export', 'compare_yesterday'):
            if name in req and type(req[name]) is not bool: raise ValueError(name + '应为布尔值')
        if 'days' in req and (type(req['days']) is not int or not 1 <= req['days'] <= MAX_DAYS):
            raise ValueError('单次业务查询支持1至31天')
        if req.get('calendar') not in (None, '', 'today', 'yesterday', 'day_before_yesterday', 'morning'):
            raise ValueError('日期类型不受支持')
        if req.get('kind') not in (None, '', '班级', '寝室', '其他'): raise ValueError('分组类型不受支持')
        if req.get('list_status') not in (None, '', 'all', 'missing', 'present', 'absent', 'pending'):
            raise ValueError('签到筛选条件不受支持')
        if req.get('session_scope') not in (None, '', 'current', 'latest', 'previous'):
            raise ValueError('场次选择不受支持')
        if req.get('compare_session_scope') not in (None, '', 'previous'):
            raise ValueError('比较场次选择不受支持')
        if req['intent'] != 'attendance' and any(req.get(k) for k in ('session_id','session_scope','compare_session_id','compare_session_scope')):
            raise ValueError('场次参数仅适用于考勤查询')
        return req

    def _bounds(self, req, now):
        today = now.date()
        if req.get('start') or req.get('end'):
            first = date.fromisoformat(req.get('start') or req['end'])
            last = date.fromisoformat(req.get('end') or req['start'])
        elif req.get('days'):
            last = today; first = today - timedelta(days=req['days'] - 1)
        else:
            offset = {'yesterday': -1, 'day_before_yesterday': -2}.get(req.get('calendar'), 0)
            first = last = today + timedelta(days=offset)
        if first > last or (last - first).days >= MAX_DAYS: raise ValueError('起止日期无效，单次最多查询31天')
        beginning = datetime.combine(first, day_time.min)
        ending = datetime.combine(last + timedelta(days=1), day_time.min)
        morning = req.get('calendar') == 'morning'
        if morning: ending = datetime.combine(last, day_time(hour=12))
        label = first.isoformat() if first == last else first.isoformat() + '至' + last.isoformat()
        if morning: label += '上午'
        return beginning, ending, label

    @staticmethod
    def _person(db, req):
        BusinessQueries._require(db, 'owners')
        people = [dict(r) for r in db.execute('SELECT owner_id,name FROM owners LIMIT 10001')]
        if req.get('person_id'):
            matches = [p for p in people if str(p['owner_id']) == req['person_id']]
        elif req.get('person'):
            value = _normal(req['person'])
            exact = [p for p in people if _normal(p['name']) == value or _normal(p['owner_id']) == value]
            matches = exact or [p for p in people if value and value in _normal(p['name'])]
        else: raise NeedsClarification('请说明要查哪位住户；当前识别身份不明确时不能代选人员。')
        if len(matches) > 1: raise NeedsClarification('有多个同名或相似姓名，请补充完整姓名或人员编号。')
        if not matches: raise NeedsClarification('登记库中没有唯一匹配的人员，请核对姓名或人员编号。')
        return matches[0]

    def _group(self, db, req, required=False):
        groups = self._groups(db)
        if req.get('group') == '全部分组': return None
        if req.get('group_id'): matches = [g for g in groups if g['id'] == req['group_id']]
        elif req.get('group'):
            value = _normal(req['group'])
            exact = [g for g in groups if _normal(g['name']) == value or _normal(g['location']) == value]
            matches = exact or [g for g in groups if value and value in _normal(g['name'])]
        elif required:
            matches = [g for g in groups if not g['archived']]
            if not matches: raise NeedsClarification('尚未设置考勤分组，请先建立班级或寝室并设置成员。')
            if len(matches) != 1: raise NeedsClarification('请说明班级、寝室或明确说全部分组。')
        else: return None
        if req.get('kind'): matches = [g for g in matches if g['kind'] == req['kind']]
        if req.get('location'): matches = [g for g in matches if _normal(g['location']) == _normal(req['location'])]
        if len(matches) > 1: raise NeedsClarification('存在同名分组，请补充分组类型或位置、寝室号。')
        if not matches:
            if not groups: raise NeedsClarification('尚未设置考勤分组，请先建立班级或寝室并设置成员。')
            raise NeedsClarification('没有唯一匹配的分组，请核对班级、寝室名称或位置。')
        return matches[0]

    def _event_scope(self, db, req, bounds):
        first, end, _label = bounds
        where = ["replace(event_time,' ','T')>=?", "replace(event_time,' ','T')<?"]
        args = [first.isoformat(), end.isoformat()]
        person = None; group = None
        if req.get('person') or req.get('person_id') or req['intent'] == 'person':
            person = self._person(db, req)
            where.append('owner_id=?'); args.append(person['owner_id'])
        if req.get('group') or req.get('group_id'):
            group = self._group(db, req, True)
            if group:
                self._require(db, 'attendance_members')
                where.append('owner_id IN (SELECT owner_id FROM attendance_members WHERE group_id=?)'); args.append(group['id'])
        return ' AND '.join(where), args, person, group

    def _resolve_session_request(self, db, req):
        """Freeze conversational selectors to real IDs before reading a roster.

        A comparison/export follow-up retains those IDs even when another
        session starts. Equal timestamps are ambiguous, never ordered by UUID.
        """
        keys = ('session_id', 'session_scope', 'compare_session_id', 'compare_session_scope')
        if req['intent'] != 'attendance' or not any(req.get(k) for k in keys): return req
        self._require(db, 'attendance_sessions', 'attendance_groups')
        req = dict(req)
        group = self._group(db, req, required=not req.get('session_id'))
        where = ' WHERE group_id=?' if group else ''
        sessions = [dict(r) for r in db.execute('SELECT id,group_id,group_name,title,status,started_at,ended_at FROM attendance_sessions' + where + ' ORDER BY started_at DESC LIMIT 1001', (group['id'],) if group else ())]
        if len(sessions) > 1000: raise NeedsClarification('场次过多，请指定场次编号。')
        def exact(sid):
            found = [s for s in sessions if s['id'] == sid]
            if not found: raise NoBusinessData('所选分组没有该考勤场次，请检查场次编号。')
            return found[0]
        def unique(candidates, empty):
            if not candidates: raise NoBusinessData(empty)
            latest = candidates[0]['started_at']
            matched = [s for s in candidates if s['started_at'] == latest]
            if len(matched) != 1: raise NeedsClarification('有多个同时间开始的场次，请明确场次编号。')
            return matched[0]
        def preceding(anchor):
            same = [s for s in sessions if s['group_id'] == anchor['group_id'] and s['id'] != anchor['id']]
            if any(s['started_at'] == anchor['started_at'] for s in same):
                raise NeedsClarification('存在开始时间相同的场次，无法判定上一场，请指定比较场次编号。')
            return unique([s for s in same if s['started_at'] < anchor['started_at']], '该分组尚无比所选场次更早的考勤记录，不能生成上一场比较。')
        scope = req.get('session_scope')
        if req.get('session_id'): anchor = exact(req['session_id'])
        elif scope == 'latest': anchor = unique(sessions, '该分组没有考勤场次记录，不能认定缺勤。')
        else:
            opens = [s for s in sessions if s['status'] == 'open']
            if len(opens) > 1: raise NeedsClarification('有多个进行中场次，请指定场次编号。')
            if not opens: raise NoBusinessData('当前没有进行中的考勤场次，请先开启场次，或明确查询最近一场。')
            anchor = opens[0]
        if scope == 'previous':
            anchor = preceding(anchor)
            for k in ('start', 'end', 'calendar', 'days'): req.pop(k, None)
        if req.get('start') or req.get('end'):
            first, end, _ = self._bounds(req, self.clock())
            began = datetime.fromisoformat(anchor['started_at'])
            if not first <= began < end:
                raise NeedsClarification('所选场次与指定日期不一致，请明确要按场次还是按日期查询。')
        day = datetime.fromisoformat(anchor['started_at']).date().isoformat()
        req.update(session_id=anchor['id'], group_id=anchor['group_id'], start=day, end=day)
        req.pop('session_scope', None); req.pop('calendar', None); req.pop('days', None)
        if req.get('compare_session_id') or req.get('compare_session_scope'):
            if req.get('compare_start') or req.get('compare_end') or req.get('compare_yesterday'):
                # Normalized follow-ups include both the ID and its date.
                if not req.get('compare_session_id'):
                    raise NeedsClarification('请分别选择比较场次或比较日期，不能同时指定两种范围。')
            other = exact(req['compare_session_id']) if req.get('compare_session_id') else preceding(anchor)
            if other['group_id'] != anchor['group_id']:
                raise NeedsClarification('上一场比较需要同一分组，请明确比较对象。')
            if other['id'] == anchor['id']: raise NeedsClarification('不能把同一场次当作上一场比较。')
            if req.get('compare_session_scope') == 'previous' and other['started_at'] >= anchor['started_at']:
                raise NeedsClarification('比较场次不是所选场次之前的记录，请核对上一场编号。')
            other_day = datetime.fromisoformat(other['started_at']).date().isoformat()
            req.update(compare_session_id=other['id'], compare_start=other_day, compare_end=other_day)
            req.pop('compare_session_scope', None); req.pop('compare_yesterday', None)
        return req

    def _attendance(self, db, req, bounds):
        self._require(db, 'attendance_groups', 'attendance_sessions', 'attendance_roster', 'attendance_marks')
        group = self._group(db, req, required=not req.get('session_id'))
        first, end, label = bounds
        where = ["replace(s.started_at,' ','T')>=?", "replace(s.started_at,' ','T')<?"]
        args = [first.isoformat(), end.isoformat()]
        if group: where.append('s.group_id=?'); args.append(group['id'])
        if req.get('session_id'): where.append('s.id=?'); args.append(req['session_id'])
        sessions = [dict(r) for r in db.execute('SELECT s.id,s.group_id,s.group_name,s.title,s.status,s.started_at,s.ended_at FROM attendance_sessions s WHERE ' + ' AND '.join(where) + ' ORDER BY s.started_at DESC LIMIT 1001', args)]
        if len(sessions) > 1000: raise ValueError('考勤场次过多，请缩小日期范围')
        group_name = group['name'] if group else '全部分组'
        if not sessions:
            return 'no_data', group_name + '在' + label + '没有考勤场次记录，不能认定缺勤。', {'group': group, 'sessions': [], 'counts': {'sessions': 0}, 'rows': []}
        if not group and req.get('session_id') and len({s['group_name'] for s in sessions}) == 1:
            group_name = sessions[0]['group_name']
        confirmed = 'attendance_absence_confirmations' in self._tables(db)
        confirmation_fields = 'a.confirmed_at,a.note AS confirmation_note' if confirmed else 'NULL AS confirmed_at,NULL AS confirmation_note'
        confirmation_join = ' LEFT JOIN attendance_absence_confirmations a ON a.session_id=r.session_id AND a.owner_id=r.owner_id ' if confirmed else ' '
        rows = [dict(r) for r in db.execute('''SELECT s.id AS session_id,s.group_name,s.kind,s.location,s.title,s.status,s.started_at,s.ended_at,s.late_minutes,
            r.owner_id,r.name,m.seen_at,m.score,''' + confirmation_fields + ''' FROM attendance_sessions s
            JOIN attendance_roster r ON r.session_id=s.id
            LEFT JOIN attendance_marks m ON m.session_id=r.session_id AND m.owner_id=r.owner_id
            ''' + confirmation_join + ' WHERE ' + ' AND '.join(where) + ' ORDER BY s.started_at DESC,r.name LIMIT 10001', args)]
        if len(rows) > 10000: raise ValueError('考勤人员记录过多，请缩小查询范围')
        if req.get('person') or req.get('person_id'):
            if req.get('person_id'): rows = [r for r in rows if r['owner_id'] == req['person_id']]
            else:
                names = {r['owner_id'] for r in rows if _normal(r['name']) == _normal(req['person'])}
                if len(names) > 1: raise NeedsClarification('名单中有多个同名人员，请指定人员编号。')
                if not names: raise NeedsClarification('所选场次名单中没有唯一匹配的人员，请核对姓名。')
                rows = [r for r in rows if r['owner_id'] in names]
        for row in rows:
            row['absence_confirmed'] = bool(row['confirmed_at']) and row['status'] == 'closed' and not row['seen_at']
            row['attendance_code'] = 'present' if row['seen_at'] else ('absent' if row['absence_confirmed'] else 'pending')
            row['attendance_status'] = row['attendance_code']
        counts = {'sessions': len(sessions), 'expected': len(rows), 'present': sum(bool(r['seen_at']) for r in rows),
                  'confirmed_absent': sum(r['absence_confirmed'] for r in rows),
                  'pending': sum(r['attendance_code'] == 'pending' for r in rows)}
        selected = req.get('list_status', 'all')
        filtered = [r for r in rows if selected == 'all' or (selected == 'missing' and not r['seen_at']) or r['attendance_status'] == selected]
        summary = '%s共%d场考勤，应到%d人次，已到%d，确认未到%d，尚未确认%d。' % (group_name, counts['sessions'], counts['expected'], counts['present'], counts['confirmed_absent'], counts['pending'])
        if selected != 'all':
            names = list(dict.fromkeys(r['name'] for r in filtered))
            summary += '筛选名单：' + ('、'.join(names[:3]) + ('等，明细见界面。' if len(names) > 3 else '。') if names else '暂无人员。')
        return 'ok', summary, {'group': group, 'sessions': sessions[:self.detail_limit], 'counts': counts,
            'session_selected': bool(req.get('session_id')),
            'list_status': selected, 'rows': filtered[:self.detail_limit], 'matching_rows': len(filtered),
            'truncated': len(filtered) > self.detail_limit,
            '_export_rows': filtered,
            'limitation': '未签到默认待确认；只有已结束场次经人工确认的记录计为确认缺勤。识别事件不能代替考勤名单。'}

    def _execute(self, db, req, bounds):
        intent = req['intent']; label = bounds[2]
        if intent == 'attendance': return self._attendance(db, req, bounds)
        if intent == 'groups':
            groups = self._groups(db)
            return ('ok' if groups else 'no_data'), '当前有%d个考勤分组。' % len(groups), {'count': len(groups), 'groups': groups[:self.detail_limit], 'truncated': len(groups) > self.detail_limit}
        self._require(db, 'owners')
        total = int(db.execute('SELECT COUNT(*) FROM owners').fetchone()[0])
        if intent == 'residents': return 'ok', '数据库当前登记%d名住户，按人员档案计数。' % total, {'counts': {'registered_residents': total}, 'current_state_only': True, 'limitation': '登记档案反映当前状态，不能据此还原过去某天的登记总人数。'}
        self._require(db, 'events')
        where, args, person, group = self._event_scope(db, req, bounds)
        kinds = {r['kind']: int(r['count']) for r in db.execute('SELECT kind,COUNT(*) AS count FROM events WHERE ' + where + ' GROUP BY kind', args)}
        if intent in ('strangers', 'overview'):
            identity = db.execute("SELECT COUNT(DISTINCT NULLIF(stranger_id,'')),SUM(CASE WHEN COALESCE(stranger_id,'')='' THEN 1 ELSE 0 END) FROM events WHERE " + where + " AND kind IN ('stranger','unrecognized')", args).fetchone()
            merged, unmerged = int(identity[0] or 0), int(identity[1] or 0)
        if intent == 'strangers':
            events = kinds.get('stranger', 0) + kinds.get('unrecognized', 0)
            summary = '%s有%d条未识别或陌生人事件，已归并%d人，另%d条未归并，不能把次数当人数。' % (label, events, merged, unmerged)
            return ('ok' if events else 'no_data'), summary, {'counts': {'events': events, 'merged_people': merged, 'unmerged_events': unmerged}, 'people_count_complete': unmerged == 0}
        if intent == 'alerts':
            confirmed = kinds.get('weapon', 0) + kinds.get('suspicious', 0) + kinds.get('suspect', 0)
            review = kinds.get('weapon_review', 0)
            summary = '%s记录确认告警%d条、待复查%d条。' % (label, confirmed, review)
            if not confirmed and not review: summary += '无记录不代表已核验设备运行正常。'
            return ('ok' if confirmed or review else 'no_data'), summary, {'counts': {'confirmed_alerts': confirmed, 'pending_review': review}, 'events_by_kind': kinds}
        owner_where = where + " AND kind='owner'"
        row = db.execute('SELECT COUNT(*) AS count,COUNT(DISTINCT owner_id) AS people,MIN(event_time) AS first_seen,MAX(event_time) AS last_seen FROM events WHERE ' + owner_where, args).fetchone()
        n = int(row['count']); people = int(row['people'])
        details = {'counts': {'registered_residents': total, 'recognition_events': n, 'recognized_people': people},
                   'first_seen': row['first_seen'], 'last_seen': row['last_seen'], 'person': person, 'group': group,
                   'limitation': '识别事件不是进门次数；没有识别记录不能据此认定缺勤。'}
        if intent == 'person':
            if n:
                try: clock = datetime.fromisoformat(row['first_seen']).strftime('%H:%M')
                except ValueError: clock = str(row['first_seen'])
                summary = '%s在%s有%d条识别记录，首次%s，不能视为进门次数。' % (person['name'], label, n, clock)
            else: summary = '%s在%s没有识别记录，不能据此认定未到或缺勤。' % (person['name'], label)
        elif intent == 'overview':
            details.update(events_by_kind=kinds)
            details['counts'].update(all_events=sum(kinds.values()), stranger_events=kinds.get('stranger', 0) + kinds.get('unrecognized', 0), merged_stranger_people=merged, unmerged_stranger_events=unmerged)
            summary = '当前登记%d人，%s共%d条事件，其中住户识别%d条、陌生或未识别%d条。' % (total, label, sum(kinds.values()), n, kinds.get('stranger', 0) + kinds.get('unrecognized', 0))
        else: summary = '%s有%d条住户识别事件，涉及%d名住户；识别次数不是进门次数。' % (label, n, people)
        return ('ok' if (sum(kinds.values()) if intent == 'overview' else n) else 'no_data'), summary, details

    def _export(self, req, normalized, details):
        repo = self.attendance_repository
        if repo is None: raise ValueError('考勤导出服务尚未就绪')
        selection = req.get('list_status', 'all')
        comparison = details.get('comparison')
        # Read exactly the roster snapshot used for the spoken counts. Never
        # re-read repo.rows here: a concurrent mark/confirmation could otherwise
        # make the CSV disagree with the interface and voice response.
        import csv, os, uuid
        from .attendance import csv_cell, STATUSES, attendance_status
        rows = list(details.get('_export_rows', []))
        if comparison:
            rows += comparison.get('details', {}).get('_export_rows', [])
            rows = list({(r['session_id'], r['owner_id']): r for r in rows}.values())
        if not rows: raise NeedsClarification('所选范围没有符合筛选条件的考勤记录，未生成空报表。')
        folder = Path(repo.export_dir); folder.mkdir(parents=True, exist_ok=True)
        path = folder / ('考勤筛选_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:8] + '.csv')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8-sig', newline='') as out:
                writer = csv.writer(out)
                writer.writerow(['分组', '类型', '位置/寝室号', '考勤场次', '开始时间', '结束时间', '场次状态', '人员编号', '姓名', '考勤结果', '首次签到时间', '识别相似度'])
                for r in rows:
                    writer.writerow([csv_cell(v) for v in (r['group_name'], r['kind'], r['location'], r['title'], r['started_at'], r['ended_at'], STATUSES[r['status']], r['owner_id'], r['name'], attendance_status(r), r['seen_at'], ('%.3f' % r['score']) if r['score'] is not None else '')])
                out.flush(); os.fsync(out.fileno())
        except BaseException: path.unlink(missing_ok=True); raise
        return {'path': str(path.resolve()), 'rows': len(rows), 'sessions': len({r['session_id'] for r in rows}), 'selection': selection,
            'comparison_included': bool(comparison)}

    @staticmethod
    def _comparison_summary(intent, bounds, details, other_bounds, other):
        def short(bound):
            first, end, _ = bound
            last = (end - timedelta(microseconds=1)).date()
            label = first.strftime('%m-%d') if first.date() == last else first.strftime('%m-%d') + '至' + last.strftime('%m-%d')
            return label + ('上午' if end.hour == 12 else '')
        left, right = details.get('counts', {}), other.get('counts', {})
        a, b = short(bounds), short(other_bounds)
        if intent == 'attendance':
            def session_label(value, fallback):
                sessions = value.get('sessions', [])
                return str(sessions[0].get('title') or fallback) if value.get('session_selected') and len(sessions) == 1 else fallback
            a, b = session_label(details, a), session_label(other, b)
        if intent == 'attendance':
            def attendance(label, counts):
                if not counts.get('sessions'): return label + '无考勤场次，不能判缺勤'
                return '%s已到%d、确认未到%d、待确认%d人次' % (label, counts['present'], counts['confirmed_absent'], counts['pending'])
            return attendance(a, left) + '；' + attendance(b, right) + '。'
        if intent == 'strangers':
            return '%s陌生或未识别%d次、归并%d人；%s共%d次、归并%d人。未归并次数分别%d和%d。' % (
                a, left['events'], left['merged_people'], b, right['events'], right['merged_people'], left['unmerged_events'], right['unmerged_events'])
        if intent == 'alerts':
            return '%s确认告警%d、待复查%d条；%s确认%d、待复查%d条。' % (
                a, left['confirmed_alerts'], left['pending_review'], b, right['confirmed_alerts'], right['pending_review'])
        if intent == 'overview':
            return '%s事件%d条、住户识别%d次；%s事件%d条、住户识别%d次。' % (
                a, left['all_events'], left['recognition_events'], b, right['all_events'], right['recognition_events'])
        if intent == 'person':
            person = (details.get('person') or {}).get('name', '该住户')
            return '%s在%s识别%d次，%s识别%d次。无识别记录不能认定缺勤。' % (
                person, a, left['recognition_events'], b, right['recognition_events'])
        return '%s住户识别%d次、%d人；%s识别%d次、%d人。识别次数不是进门次数。' % (
            a, left['recognition_events'], left['recognized_people'], b, right['recognition_events'], right['recognized_people'])

    def _evidence(self, result):
        req = result.get('request', {}); details = result.get('details', {})
        intent = req.get('intent') if isinstance(req.get('intent'), str) else ''
        comparison = details.get('comparison', {})
        sessions = details.get('sessions', [])
        export = details.get('export', {})
        labels = {'recognitions':'住户识别事件','strangers':'陌生及未识别事件','alerts':'告警记录',
            'attendance':'场次考勤','person':'个人识别记录','residents':'当前住户档案','groups':'当前分组目录','overview':'事件概况'}
        source = self._query_path(intent)
        independent = source.resolve() != self.path.resolve()
        repo_mode = getattr(self.attendance_repository, 'mode', '')
        source_label = ('演示考勤数据库' if independent and repo_mode == 'demo' else '独立考勤数据库') if independent else '正式业务数据库'
        path = export.get('path', '')
        return {'question':'', 'route':'', 'source_label':source_label, 'read_at':result.get('read_at'),
            'status':result.get('status'), 'summary':result.get('summary',''),
            'conditions':{'intent':labels.get(intent,intent),
                'period':result.get('period',{}), 'person':req.get('person_id') or req.get('person',''),
                'group':(details.get('group') or {}).get('name',req.get('group','')),
                'session': [{'id':s['id'],'title':s.get('title',''),'status':s.get('status','')} for s in sessions],
                'list_status':req.get('list_status','all'),
                'comparison':{'period':comparison.get('period',{}),'session_id':req.get('compare_session_id','')} if comparison else {}},
            'counts':dict(details.get('counts',{})),
            'session_statuses':list(dict.fromkeys(s.get('status','') for s in sessions)),
            'limitation':details.get('limitation',''),
            'export':{'ready':bool(path and Path(path).is_file()),'path':path,'rows':export.get('rows',0)}}

    def query(self, request, allow_export=False):
        """Execute a validated operation; only explicitly authorized exports write files."""
        now = self.clock(); began = time.monotonic(); req = {}; bounds = None
        result = {'source': 'live_sqlite_read_transaction', 'read_at': now.isoformat(timespec='seconds'),
            'business_read_ms':None,'export_ms':None}
        try:
            req = self._validate(request); bounds = self._bounds(req, now)
            if req['intent'] in ('residents', 'groups') and (
                    bounds[0].date() != now.date() or
                    (bounds[1] - timedelta(microseconds=1)).date() != now.date() or
                    req.get('calendar') == 'morning'):
                raise NeedsClarification('登记档案与分组目录只反映当前状态，没有所选日期或区间的历史快照，不能还原该日总数；可查询当前登记人数或当前分组。')
            if req.get('export') and (req['intent'] != 'attendance' or allow_export is not True):
                raise NeedsClarification('导出需要用户明确提出考勤导出请求，模型不能自行创建文件。')
            read_began = time.monotonic()
            with self._connect(req['intent']) as db:
                req = self._resolve_session_request(db, req)
                bounds = self._bounds(req, now)
                status, summary, details = self._execute(db, req, bounds)
                if req.get('compare_start') or req.get('compare_end') or req.get('compare_yesterday') or req.get('compare_session_id'):
                    if req['intent'] in ('residents', 'groups'):
                        raise NeedsClarification('登记档案与分组目录反映当前状态，不能据此还原过去某天的总数。')
                    compare_req = dict(req)
                    for key in ('compare_start', 'compare_end', 'compare_yesterday', 'compare_session_id', 'compare_session_scope', 'export', 'session_id', 'session_scope'): compare_req.pop(key, None)
                    if req.get('compare_session_id'): compare_req['session_id'] = req['compare_session_id']
                    if req.get('compare_yesterday'):
                        yesterday = (now.date() - timedelta(days=1)).isoformat()
                        compare_req['start'] = yesterday
                        compare_req['end'] = yesterday
                    else:
                        compare_req['start'] = req.get('compare_start') or req.get('compare_end')
                        compare_req['end'] = req.get('compare_end') or req.get('compare_start')
                    compare_req.pop('calendar', None); compare_req.pop('days', None)
                    other_bounds = self._bounds(compare_req, now)
                    other_status, other_summary, other = self._execute(db, compare_req, other_bounds)
                    left_counts, right_counts = details.get('counts', {}), other.get('counts', {})
                    details['comparison'] = {'status': other_status, 'period': {'start': other_bounds[0].date().isoformat(), 'end': (other_bounds[1] - timedelta(microseconds=1)).date().isoformat()},
                        'summary': other_summary, 'details': other,
                        'difference': {k: left_counts[k] - right_counts[k] for k in left_counts.keys() & right_counts.keys() if type(left_counts[k]) is int and type(right_counts[k]) is int}}
                    summary = self._comparison_summary(req['intent'], bounds, details, other_bounds, other)
            result['business_read_ms'] = round((time.monotonic()-read_began)*1000,2)
            normalized = dict(req, start=bounds[0].date().isoformat(), end=(bounds[1] - timedelta(microseconds=1)).date().isoformat())
            if req.get('export'):
                empty_primary = status == 'no_data'
                comparison_has_records = details.get('comparison', {}).get('status') == 'ok'
                if empty_primary and not comparison_has_records:
                    raise NeedsClarification(summary + '未生成空报表。')
                export_began = time.monotonic()
                exported = self._export(req, normalized, details)
                result['export_ms'] = round((time.monotonic()-export_began)*1000,2)
                details['export'] = exported
                summary = '已导出%s%d场考勤，共%d条人员记录。' % ('查询与对比两期共' if exported.get('comparison_included') else '', exported['sessions'], exported['rows'])
                if empty_primary: summary += '查询期无场次，文件仅含对比期记录。'
                status = 'ok'
            result.update(status=status, summary=summary, details=details, request=normalized,
                period={'start': normalized['start'], 'end': normalized['end'], 'label': bounds[2]},
                retention_days=self.retention_days,
                retention_limited=bounds[0].date() < (now.date() - timedelta(days=self.retention_days - 1)))
        except NoBusinessData as exc: result.update(status='no_data', summary=str(exc), details={}, request=req)
        except NeedsClarification as exc: result.update(status='needs_clarification', summary=str(exc), details={}, request=req)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            result.update(status='error', summary='业务查询未完成：' + str(exc), details={}, request=req)
        def remove_private(value):
            if isinstance(value, dict):
                value.pop('_export_rows', None)
                for child in value.values(): remove_private(child)
            elif isinstance(value, list):
                for child in value: remove_private(child)
        remove_private(result)
        result['query_ms'] = round((time.monotonic() - began) * 1000, 2)
        result['evidence'] = self._evidence(result)
        return result
