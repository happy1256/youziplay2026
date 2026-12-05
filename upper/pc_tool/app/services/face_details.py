"""Read-only person/event details and confined snapshot resolution."""
from pathlib import Path
import sqlite3
from contextlib import closing

KIND_TEXT={'owner':'认出住户','stranger':'陌生人','unrecognized':'未识别',
           'system':'系统/登记','weapon':'武器告警','weapon_review':'武器待复查'}


def resolve_snapshot(root,value):
    root=Path(root).resolve()
    if not str(value or '').strip():return None
    candidate=Path(str(value)).expanduser()
    path=(candidate if candidate.is_absolute() else root/candidate).resolve()
    try:path.relative_to(root)
    except ValueError:raise ValueError('照片路径不在项目数据目录内')
    return path


class FaceDetailsService:
    def __init__(self,database,root):
        self.database=Path(database);self.root=Path(root)

    @staticmethod
    def _fields(row):
        values=[('编号',row.get('owner_id')),('姓名',row.get('name')),('性别',row.get('gender')),
                ('电话',row.get('phone')),('登记时间',row.get('created_at')),('更新时间',row.get('updated_at')),
                ('特征版本',row.get('dense_descriptor') or row.get('descriptor')),
                ('登记样本数',row.get('dense_samples'))]
        return [(name,str(value) if value is not None and str(value) else '未填写') for name,value in values]

    @staticmethod
    def _add_image(result,label,path):
        if path and not any(item.get('path')==str(path) for item in result['images']):
            result['images'].append({'label':label,'path':str(path)})

    def load(self,kind,identifier):
        result={'title':'人脸详情','fields':[],'images':[]}
        if kind=='photo':
            result.update(title='采集照',fields=[('照片路径',str(identifier))])
            self._add_image(result,'采集照',identifier);return result
        if kind=='live':
            row=dict(identifier)
            result['title']='当前人脸信息'
            result['fields']=[('姓名',row.get('name') or '身份尚未确认'),
                ('识别状态',row.get('status') or '正在检测'),
                ('相似度','%.2f'%float(row.get('score',0))),
                ('说明','当前曝光的检测信息，不代表已建立住户档案')]
            if row.get('frame') is not None:
                result['images'].append({'label':'当前人脸','frame':row['frame'],'box':row.get('box')})
            return result
        if not self.database.is_file():raise FileNotFoundError('未找到项目人脸数据库')
        with closing(sqlite3.connect(self.database.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            if kind=='owner':
                row=db.execute('SELECT * FROM owners WHERE owner_id=?',(str(identifier),)).fetchone()
                if row is None:raise ValueError('该住户档案不存在或已被删除')
                row=dict(row);result.update(title='住户详情 · '+str(row.get('name') or identifier),fields=self._fields(row))
                self._add_image(result,'住户登记照',row.get('photo_path'))
                event=db.execute("SELECT * FROM events WHERE owner_id=? AND kind='owner' ORDER BY id DESC LIMIT 1",(str(identifier),)).fetchone()
                if event:
                    result['fields'] += [('最近识别时间',str(event['event_time'])),('最近相似度','%.2f'%float(event['score']))]
                    self._add_image(result,'最近识别快照',event['snap_path'])
                # Historical event-window limits must not hide the enrollment photo.
                if not result['images']:
                    event=db.execute("SELECT snap_path FROM events WHERE owner_id=? AND COALESCE(snap_path,'')!='' ORDER BY id DESC LIMIT 1",(str(identifier),)).fetchone()
                    if event:self._add_image(result,'历史采集照',event['snap_path'])
            elif kind=='event':
                if isinstance(identifier,bool):raise ValueError('事件编号无效')
                try:event_id=int(identifier)
                except (ValueError,TypeError):raise ValueError('事件编号无效') from None
                row=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
                if row is None:raise ValueError('该识别记录不存在或已按保留期清理')
                row=dict(row)
                result.update(title='识别记录详情',fields=[('事件编号',str(row['id'])),
                    ('类型',KIND_TEXT.get(row['kind'],row['kind'])),('对象',str(row.get('name') or row.get('stranger_id') or '未确认身份')),
                    ('识别时间',str(row['event_time'])),('相似度','%.2f'%float(row.get('score') or 0))])
                self._add_image(result,'本次识别快照',row.get('snap_path'))
                if row.get('owner_id'):
                    owner=db.execute('SELECT * FROM owners WHERE owner_id=?',(row['owner_id'],)).fetchone()
                    if owner:
                        owner=dict(owner);result['fields']+=self._fields(owner)
                        self._add_image(result,'住户登记照',owner.get('photo_path'))
                    else:result['fields'].append(('住户档案','已删除，仍可查看该次识别记录'))
                elif not row.get('stranger_id') and row['kind']=='unrecognized':
                    result['fields'].append(('档案状态','本次未确认身份，尚未合并为个人档案'))
            elif kind=='stranger':
                row=db.execute('SELECT * FROM strangers WHERE stranger_id=?',(str(identifier),)).fetchone()
                if row is None:raise ValueError('该陌生人档案不存在')
                row=dict(row);result.update(title='陌生人档案',fields=[('编号',str(row.get('stranger_id'))),
                    ('出现次数',str(row.get('hits') or 0)),('首次记录',str(row.get('created_at') or '')),
                    ('最近出现',str(row.get('last_seen') or '')),('备注',str(row.get('description') or '未填写'))])
                for key,label in [('face_path','人脸采集照'),('source_path','原始画面'),('body_path','全身采集照')]:
                    self._add_image(result,label,row.get(key))
            else:raise ValueError('不支持的详情类型')
        return result


def prepare_detail_images(result,root,max_size=(660,440)):
    """Decode/thumbnail outside Tk; missing photos never hide the metadata."""
    from PIL import Image,ImageOps
    output=[]
    for item in result.get('images',[]):
        prepared={'label':item['label'],'image':None,'error':'','path':item.get('path','')}
        try:
            if item.get('frame') is not None:
                frame=item['frame']
                if item.get('box'):
                    x,y,w,h=map(int,item['box']);height,width=frame.shape[:2]
                    crop=frame[max(0,y):min(height,y+h),max(0,x):min(width,x+w)]
                    if crop.size:frame=crop
                source=Image.fromarray(frame[:,:,::-1]).convert('RGB')
            else:
                path=resolve_snapshot(root,item.get('path'))
                if path is None or not path.is_file():raise FileNotFoundError('照片文件不存在，可能已清理或未恢复')
                with Image.open(path) as opened:source=ImageOps.exif_transpose(opened).convert('RGB')
            source.thumbnail(max_size);prepared['image']=source
        except Exception as exc:prepared['error']=str(exc)
        output.append(prepared)
    return output
