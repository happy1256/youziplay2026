"""Bounded read-only startup checks; configuration is not a network probe."""
import math,time

def health_snapshot(app):
    checks=[]
    def add(key,item,status,detail):checks.append(dict(key=key,item=item,status=status,detail=str(detail)))
    camera=app.camera.stats();control=app.control.snapshot();gimbal=control.get('gimbal') or {}
    vision=app.vision.status();dialog=app.dialog.snapshot()
    demo=getattr(app.attendance.repository,'mode','formal')=='demo'
    attendance=app.attendance.snapshot()
    add('camera','摄像头','正常' if camera.get('state')=='online' else '等待设备',camera.get('state_text',camera.get('state','未知')))
    add('vision','人脸识别','就绪' if getattr(app.vision,'ready',False) else '准备中',app.vision.summary())
    healthy=bool(gimbal.get('healthy'))
    add('serial','下位机','在线' if healthy else '等待连接','固件 %s；反馈为PWM估算，非实测角度'%gimbal.get('firmware_version','未知'))
    add('tracking','运动授权','跟踪中' if control.get('tracking') else '已停止','重连后需重新开启跟踪')
    add('attendance','考勤模式','演示模式' if demo else '正式模式','考勤服务就绪' if attendance.get('ready') else attendance.get('error') or '恢复中')
    add('audio','语音监听','监听中' if dialog.get('listening') else '未监听',dialog.get('stage','未知'))
    configured=getattr(app,'_api_configured',None)
    add('api','云端对话','待检查' if configured is None else '已配置' if configured else '未配置','联网状态以实际请求结果为准')
    lag=list(getattr(app,'_lag_samples',()))
    values=sorted(x for x in lag if isinstance(x,(float,int)) and math.isfinite(x))
    p95=values[min(len(values)-1,int(len(values)*.95))] if values else None
    add('ui','UI响应','采样中' if len(values)<20 else '达标' if p95<80 else '需检查',
        'P95 %.1fms；%d次采样'%(p95,len(values)) if p95 is not None else '尚无采样')
    ages=sorted(getattr(app,'_face_age_samples',()))
    age95=ages[min(len(ages)-1,int(len(ages)*.95))] if ages else None
    add('age','人脸结果年龄','采样中' if len(ages)<10 else '达标' if age95<300 else '需检查',
        '软件采集时间口径；P95 %.1fms'%age95 if age95 is not None else '尚无有效帧采样')
    return {'schema':1,'updated_monotonic':time.monotonic(),'mode':'demo' if demo else 'formal','checks':checks,
        'mode_note':('当前演示考勤库独立；人脸登记与识别事件仍使用正式住户库。' if demo else
                     '当前使用正式考勤数据；可在分组与考勤页切换独立演示模式。'),
        'mode_switch_pending':bool(getattr(app,'_attendance_mode_pending',False)),
        'physical_angle_verified':False,'mechanical_stop_verified':False,'network_probed':False}
