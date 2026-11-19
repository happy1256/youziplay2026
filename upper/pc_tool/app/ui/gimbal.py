"""C30D UART3 controls and protocol-v2 feedback."""
from __future__ import annotations
import math
from tkinter import ttk, messagebox
from .base import Page


class GimbalPage(Page):
    title = '云台'

    def __init__(self, master, app):
        super().__init__(master, app)
        self.columnconfigure(0, weight=1)
        link = ttk.LabelFrame(self, text='C30D · Type-C → UART3 · C6/B14', padding=10)
        link.grid(row=0, column=0, sticky='ew')
        ttk.Label(link, text='串口：' + app.config.serial.gimbal_port).grid(row=0, column=0, sticky='w')
        for col, (label, command) in enumerate([
                ('连接', self.connect), ('断开', self.disconnect), ('诊断', self.diagnose)], 1):
            ttk.Button(link, text=label, command=command).grid(row=0, column=col, padx=4)
        self.link_label = ttk.Label(link, text='未连接')
        self.link_label.grid(row=1, column=0, columnspan=4, sticky='w')
        self.stats_label = ttk.Label(link)
        self.stats_label.grid(row=2, column=0, columnspan=4, sticky='w')
        self.diag_label = ttk.Label(link, wraplength=950)
        self.diag_label.grid(row=3, column=0, columnspan=4, sticky='w')
        monitor = ttk.LabelFrame(self, text='双轴舵机观测 · 5Hz', padding=10)
        monitor.grid(row=1, column=0, sticky='ew', pady=(8,0))
        columns = [('axis','通道'),('target','目标°'),('estimate','PWM估算°'),('pwm','脉宽us'),
                   ('speed','规划°/s'),('error','误差px'),('pid','视觉P/I/D'),('limit','限位')]
        for col, (_, title) in enumerate(columns):
            ttk.Label(monitor, text=title).grid(row=0,column=col,padx=5,sticky='w')
        self.axis_labels = []
        for row, channel in enumerate(('C6 水平','B14 俯仰'),1):
            labels = {}
            for col, (key, _) in enumerate(columns):
                labels[key] = ttk.Label(monitor,text=channel if key=='axis' else '--')
                labels[key].grid(row=row,column=col,padx=5,sticky='w')
            self.axis_labels.append(labels)
        self.monitor_label = ttk.Label(monitor,text='等待下位机观测回传')
        self.monitor_label.grid(row=3,column=0,columnspan=8,sticky='w',pady=(5,0))
        ttk.Label(monitor,text='普通三线PWM：角度为PWM换算值；实际角度、电流、温度、接入/堵转检测无反馈接口。',
                  wraplength=950).grid(row=4,column=0,columnspan=8,sticky='w')
        jog = ttk.LabelFrame(self, text='点动 / WASD（输入框外按键有效）', padding=10)
        jog.grid(row=2, column=0, sticky='ew', pady=10)
        ttk.Label(jog, text='步进角度').grid(row=0, column=0)
        self.step_var = ttk.Entry(jog, width=8)
        self.step_var.insert(0, str(app.config.gimbal.jog_step_deg))
        self.step_var.grid(row=0, column=1)
        directions = [('左上', -1, 1), ('上 W', 0, 1), ('右上', 1, 1),
                      ('左 A', -1, 0), ('回原位 C', None, None), ('右 D', 1, 0),
                      ('左下', -1, -1), ('下 S', 0, -1), ('右下', 1, -1)]
        for i, (text, dx, dy) in enumerate(directions):
            command = self.center if dx is None else lambda dx=dx, dy=dy: self.jog(dx, dy)
            ttk.Button(jog, text=text, width=10, command=command).grid(
                row=1+i//3, column=i%3, padx=3, pady=3)
        pose = ttk.LabelFrame(self, text='绝对显示角度：90°为原位；C6 0～180°、B14 60～120°', padding=10)
        pose.grid(row=3, column=0, sticky='ew')
        self.pan_var, self.tilt_var = ttk.Entry(pose, width=8), ttk.Entry(pose, width=8)
        for col, (name, widget) in enumerate([('PAN C6 右正', self.pan_var), ('TILT B14 上正', self.tilt_var)]):
            ttk.Label(pose, text=name).grid(row=0, column=col*2)
            widget.insert(0, '90')
            widget.grid(row=0, column=col*2+1, padx=5)
        ttk.Button(pose, text='发送', command=self.send_angles).grid(row=0, column=4)
        ttk.Button(pose, text='保持当前位置', command=self.hold).grid(row=0, column=5)
        ttk.Button(pose, text='停止并保持', command=self.release).grid(row=0, column=6)
        track = ttk.LabelFrame(self, text='人脸跟踪', padding=10)
        track.grid(row=4, column=0, sticky='ew', pady=10)
        ttk.Button(track, text='开始扫描/追踪', command=self.start_tracking).grid(row=0, column=0)
        ttk.Button(track, text='停止跟踪', command=self.stop_tracking).grid(row=0, column=1)
        self.tracking_label = ttk.Label(track)
        self.tracking_label.grid(row=0, column=2)
        self.pid_entries=[]
        for axis,name in enumerate(('pan','tilt')):
            row=axis+1
            ttk.Label(track,text=('C6' if axis==0 else 'B14')+' 视觉PID').grid(row=row,column=0,sticky='w')
            values=[]
            for col,term in enumerate(('kp','ki','kd'),1):
                entry=ttk.Entry(track,width=7)
                entry.insert(0,str(getattr(app.config.gimbal,'visual_'+name+'_'+term)))
                entry.grid(row=row,column=col,padx=3,pady=2)
                values.append(entry)
            self.pid_entries.append(values)
            ttk.Button(track,text='应用 P / I / D',command=lambda axis=axis:self.apply_visual_pid(axis)).grid(row=row,column=4)
        ttk.Label(self, text='115200 8N1；0x58 握手确认协议2后可跟踪。空格停止跟踪并保持。\n'
                  'C6 水平、B14 俯仰；人脸误差统一到320宽，由C30D执行PID/限速。\n'
                  'OLED显示电压、PWM和占空比；方向装反时在设置页翻转对应误差方向。',
                  wraplength=950).grid(row=5, column=0, sticky='w')
        self._key_binding = self.winfo_toplevel().bind('<KeyPress>', self._key, add='+')

    def destroy(self):
        if self._key_binding:
            self.winfo_toplevel().unbind('<KeyPress>', self._key_binding)
        super().destroy()

    def _key(self, event):
        if not self.winfo_ismapped() or event.widget.winfo_class() in ('Entry', 'TEntry', 'Text', 'TCombobox'):
            return
        key = event.keysym.lower()
        if key in ('w', 'a', 's', 'd'):
            self.jog(*{'w': (0, 1), 's': (0, -1), 'a': (-1, 0), 'd': (1, 0)}[key])
        elif key == 'c': self.center()
        elif key == 'space': self.release()
        else: return
        return 'break'

    def on_show(self): self.start_tick(200, self.refresh)

    def connect(self):
        self.disconnect()
        self.app.config.gimbal.enabled = True
        self.app.config.serial.gimbal_enabled = True
        self.app.control.start_gimbal()

    def disconnect(self):
        self.app.control.stop_tracking()
        if self.app.control.gimbal is not None:
            self.app.control.gimbal.stop()
            self.app.control.gimbal = None

    def center(self):
        self.app.control.stop_tracking()
        self.app.control.center()

    def hold(self):
        self.app.control.stop_tracking()
        self.app.control.hold()

    def release(self): self.app.control.release()

    def jog(self, dx, dy):
        try:
            step = float(self.step_var.get())
            if not math.isfinite(step) or not 0 < step <= 10: raise ValueError()
        except ValueError:
            messagebox.showwarning('云台', '步进角度应在 0～10 度之间')
            return
        self.app.control.stop_tracking()
        self.app.control.jog(dx*step, dy*step)

    def send_angles(self):
        try:
            pan, tilt = float(self.pan_var.get())-90., float(self.tilt_var.get())-90.
            if not math.isfinite(pan) or not math.isfinite(tilt): raise ValueError()
            self.app.control.stop_tracking()
            self.app.control.set_pose(pan, tilt)
        except ValueError:
            messagebox.showwarning('云台', '角度必须为有限数字')

    def start_tracking(self): self.app.control.start_tracking(self.app.camera, self.app.vision)
    def stop_tracking(self): self.app.control.stop_tracking()

    def apply_visual_pid(self,axis):
        try:
            gains=tuple(float(entry.get()) for entry in self.pid_entries[axis])
            link=self.app.control.gimbal
            if link is None or not link.supports_visual_controls():
                raise ValueError('需要已连接的v1.12固件')
            link.set_visual_pid(axis,*gains)
            name='pan' if axis==0 else 'tilt'
            for term,value in zip(('kp','ki','kd'),gains):
                setattr(self.app.config.gimbal,'visual_'+name+'_'+term,value)
            self.app.config.save()
            self.app.log(('C6' if axis==0 else 'B14')+'视觉PID已发送并保存到上位机配置')
        except (ValueError,TypeError) as exc:
            messagebox.showwarning('视觉PID',str(exc))

    def diagnose(self):
        link = self.app.control.gimbal
        self.diag_label.configure(text=str(link.probe()) if link else '链路未启动')

    def refresh(self):
        state = self.app.control.snapshot()
        gimbal = state['gimbal']
        if gimbal:
            self.link_label.configure(text='{}｜{}｜{}{}'.format(
                gimbal['state'], gimbal['port'], '模拟模式｜' if gimbal['dry_run'] else '',
                '握手：' + gimbal['handshake_state']),
                foreground='#1a7f37' if gimbal['healthy'] else '#b42318')
            mv = gimbal.get('battery_mv')
            battery = '--' if mv is None else '{:.2f}V'.format(mv / 1000.0)
            self.stats_label.configure(text='PWM估算 PAN {:.1f}° / TILT {:.1f}°｜电池 {}｜TX {} RX {}｜固件 {} 协议 {}'.format(
                (gimbal['actual_pan'] or 0)+90, (gimbal['actual_tilt'] or 0)+90, battery,
                gimbal['stats']['tx_frames'], gimbal['stats']['rx_frames'],
                gimbal['firmware_version'] or '--', gimbal['protocol_version'] or '--'))
            if gimbal['error']: self.diag_label.configure(text=gimbal['error'])
            elif gimbal.get('home_active'): self.diag_label.configure(text='下位机启动原位保持中，等待完成后接受新指令')
            else: self.diag_label.configure(text='')
            observation = gimbal.get('observation')
            fresh = gimbal.get('observation_fresh',False)
            for axis, labels in enumerate(self.axis_labels):
                values = observation['axes'][axis] if observation and fresh else None
                fields = ({'target':'{:.2f}'.format(values['target_deg']+90),
                           'estimate':'{:.2f}'.format(values['estimated_deg']+90),
                           'pwm':str(values['pwm_us']), 'speed':'{:+.1f}'.format(values['planned_speed_dps']),
                           'error':str(values['error_px']) if observation['visual_valid'] else '--',
                           'pid':'{:.2f}/{:.2f}/{:.2f}'.format(values['kp'],values['ki'],values['kd']),
                           'limit':'到达' if values['at_limit'] else '正常'} if values else {})
                for key,label in labels.items():
                    if key != 'axis': label.configure(text=fields.get(key,'--'))
            if observation and fresh:
                self.monitor_label.configure(text='回传年龄 {:.0f}ms｜下位机收帧 {} / 错帧 {}｜视觉 {}'.format(
                    gimbal['observation_age']*1000,observation['rx_frames'],observation['rx_errors'],
                    '有效' if observation['visual_valid'] else '无目标'))
            else:
                self.monitor_label.configure(text='观测数据已过期' if observation else '等待v1.9下位机观测回传')
        else:
            self.link_label.configure(text='未连接', foreground='#b42318')
            self.stats_label.configure(text='')
            self.monitor_label.configure(text='未连接')
            for labels in self.axis_labels:
                for key,label in labels.items():
                    if key != 'axis': label.configure(text='--')
        info=state.get('tracking_info',{})
        if state['tracking'] and info.get('valid'):
            ex,ey=info['error_px']
            text='跟踪中｜误差 {:+.0f}/{:+.0f}px｜图像 {:.0f}ms｜更新 {}'.format(
                ex,ey,info.get('age_ms',0),info.get('updates',0))
        else:
            text=('往复扫描中' if (state.get('gimbal') or {}).get('search_active') else '等待人脸/准备续扫') if state['tracking'] else '已停止'
        self.tracking_label.configure(text=text)
