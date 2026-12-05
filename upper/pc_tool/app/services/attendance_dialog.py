"""Deterministic attendance queries/exports; no model-generated SQL or paths."""
from datetime import date,datetime,timedelta
import re
from .attendance import date_bounds

class AttendanceDialog:
    def __init__(self,repository,on_export=None):
        self.repository=repository;self.on_export=on_export or (lambda _:None);self.pending=None

    def answer(self,text):
        request=bool(re.search(r'考勤|签到|查寝|到课|出勤|到齐|缺勤|谁没来|谁没到',text))
        export=bool(re.search(r'导出|导出来|生成.*(?:报表|表格)|export',text,re.I))
        groups=None
        if not request and export:
            groups=self.repository.groups(True);request=any(g['name'] in text for g in groups)
            if not request and not self.pending and re.search(r'数据|记录|报表|表格',text):
                return '自动导出目前支持分组考勤，请说明分组和日期，例如“导出自动化1班今天的考勤”。'
        if not request and not self.pending:return ''
        if not request and not re.search(r'班|寝|宿舍|全部|所有',text) and not any(g['name'] in text for g in self.repository.groups(True)):
            self.pending=None;return ''
        query=bool(re.search(r'查询|查看|统计|怎么样|情况|多少|谁|名单',text))
        action='export' if export else ('query' if query else self.pending[0] if self.pending else 'query')
        first,last=self.pending[1:] if self.pending else (date.today(),date.today())
        relative=[token for token in ('今天','昨天','前天','明天','后天') if token in text]
        if len(relative)>1:return '请用YYYY-MM-DD起止日期指定这段考勤范围。'
        if relative:
            shift={'今天':0,'昨天':-1,'前天':-2,'明天':1,'后天':2}[relative[0]]
            first=last=date.today()+timedelta(days=shift)
        else:
            days=re.search(r'(?:最近|近|过去)\s*(\d{1,3})\s*天',text)
            exact=re.findall(r'\d{4}-\d{2}-\d{2}',text)
            if days:
                if not 1<=int(days[1])<=367:return '单次考勤查询或导出支持1～367天，请缩小范围。'
                last=date.today();first=last-timedelta(days=int(days[1])-1)
            elif exact:
                if len(exact)>2:return '请指定一段明确的起止日期，最多填写两个日期。'
                try:
                    first=datetime.strptime(exact[0],'%Y-%m-%d').date()
                    last=datetime.strptime(exact[-1],'%Y-%m-%d').date()
                except ValueError:return '日期无效，请使用YYYY-MM-DD格式。'
            elif re.search(r'(?:最近|过去|近|上|下|这|本|未来).{0,5}(?:天|周|月|年)|去年|今年|\d+月\d+日|\d{4}[/年]\d',text):
                return '请用“今天”“昨天”“最近7天”或YYYY-MM-DD起止日期指定考勤范围。'
        try:date_bounds(str(first),str(last))
        except ValueError as exc:return str(exc)
        groups=self.repository.groups(True) if groups is None else groups
        # Remove a short-name match only when a longer name covers the same
        # text span. Separate mentions of different groups must be clarified.
        matches=[(g,match.start(),match.end()) for g in groups for match in re.finditer(re.escape(g['name']),text)]
        matches=[item for item in matches if not any(other[1]<=item[1] and other[2]>=item[2] and
                 len(other[0]['name'])>len(item[0]['name']) for other in matches)]
        candidates=list({g['id']:g for g,_start,_end in matches}.values())
        if candidates and len({g['name'] for g in candidates})==1:
            disambiguation=text.replace(candidates[0]['name'],'')
            for kind in ('班级','寝室'):
                if kind in disambiguation:candidates=[g for g in candidates if g['kind']==kind]
            located=[g for g in candidates if g['location'] and g['location'] in disambiguation]
            if located:candidates=located
        all_groups=bool(re.search(r'(?:全部|所有)(?:的)?分组',text))
        if not candidates and re.search(r'(?:全部|所有)(?:的)?(?:班级|寝室|宿舍)',text):
            self.pending=(action,first,last)
            return '请指定一个班级或寝室；如果需要跨所有类型导出，请明确说“全部分组”。'
        if all_groups:group=None;label='全部分组'
        elif len(candidates)==1:group=candidates[0]['id'];label=candidates[0]['name']
        elif not candidates and len(groups)==1 and not re.search(r'班|寝|宿舍',text):group=groups[0]['id'];label=groups[0]['name']
        else:
            self.pending=(action,first,last)
            if not groups:return '尚未设置考勤分组，请先在“分组与考勤”页建立班级或寝室并设置成员。'
            labels=['%s%s%s'%(g['name'],'（'+g['kind'],('，'+g['location'] if g['location'] else '')+'）') for g in (candidates or groups)[:5]]
            return '请明确要'+('导出' if action=='export' else '查询')+'的分组：'+'、'.join(labels)+'；或明确说“全部分组”。'
        self.pending=None
        if action=='export':
            result=self.repository.export(group,str(first),str(last));self.on_export(result)
            return '已导出%s的%d场考勤，共%d条人员记录。文件：%s'%(label,result['sessions'],result['rows'],result['path'])
        result=self.repository.summary(group,str(first),str(last))
        if not result['sessions']:return '%s在%s至%s没有考勤场次记录。'%(label,first,last)
        if re.search(r'谁|名单|姓名',text):
            missing=bool(re.search(r'未|没|缺',text))
            rows=self.repository.rows(group,str(first),str(last))
            confirmed=bool(re.search(r'确认.{0,3}缺勤|已确认.{0,3}未到|缺勤',text))
            selected=[r for r in rows if r.get('attendance_code')=='absent'] if confirmed else [r for r in rows if bool(r['seen_at'])!=missing]
            names=list(dict.fromkeys(r['name'] for r in selected))
            label_state='确认缺勤' if confirmed else ('未签到' if missing else '已签到')
            return '%s，所选范围存在%s记录的人员：%s。未签到不等于确认缺勤，结束场次后仍需人工核实。'%(label,label_state,
                '、'.join(names[:15])+('等%d人'%len(names) if len(names)>15 else '') if names else '无')
        return '%s在%s至%s共%d场考勤：应到%d人次，已到%d人次，人工确认缺勤%d人次，尚未确认%d人次。'%(label,first,last,
            result['sessions'],result['total'],result['present'],result['absent'],result['pending'])
