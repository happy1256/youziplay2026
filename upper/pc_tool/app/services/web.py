"""浏览器界面（兜底方案）：VNC/桌面都起不来时，用手机或电脑浏览器操作。

只用标准库 http.server 实现，不引入 Flask 依赖：
    GET  /                 操作页面
    GET  /stream           MJPEG 实时画面
    GET  /api/state        云台/摄像头状态 JSON
    GET  /api/gimbal?pan=..&tilt=..&mode=pose|jog|center|hold
    GET  /api/voice?id=0x01
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from core.config import Config
from core.protocol import v4

INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>安保巡查上位机</title>
<style>
 body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;background:#0f141a;color:#e6edf3}
 header{padding:12px 18px;background:#161b22;border-bottom:1px solid #232a33;font-size:18px}
 main{display:flex;flex-wrap:wrap;gap:16px;padding:16px}
 .card{background:#161b22;border:1px solid #232a33;border-radius:10px;padding:14px;flex:1 1 320px}
 img{width:100%;border-radius:8px;background:#000;min-height:180px}
 button{background:#22303f;color:#e6edf3;border:1px solid #2f3d4d;border-radius:8px;padding:8px 12px;margin:4px;cursor:pointer}
 button:hover{background:#2b3b4d}
 .row{display:flex;flex-wrap:wrap}
 code{color:#7ee787}
</style></head><body>
<header>安保巡查上位机 · C30D 云台</header>
<main>
 <div class="card"><img id="video" src="/stream" alt="画面"></div>
 <div class="card">
   <h3>状态</h3><pre id="state">加载中…</pre>
   <h3>云台</h3>
   <div class="row">
     <button onclick="g('mode=jog&pan=-5&tilt=0')">左</button>
     <button onclick="g('mode=jog&pan=5&tilt=0')">右</button>
     <button onclick="g('mode=jog&pan=0&tilt=5')">上</button>
     <button onclick="g('mode=jog&pan=0&tilt=-5')">下</button>
     <button onclick="g('mode=center')">回中</button>
     <button onclick="g('mode=hold')">保持</button>
   </div>
   <h3>常用语音</h3>
   <div class="row" id="voice"></div>
 </div>
</main>
<script>
const voiceCmds=[[1,"开始巡逻"],[2,"停止巡逻"],[14,"立即报警"],[15,"关闭警报"],[18,"抓拍取证"],[41,"播放警告"],[43,"播放疏散"],[44,"礼貌接待"]];
const box=document.getElementById('voice');
for(const [id,name] of voiceCmds){const b=document.createElement('button');b.textContent=name;b.onclick=()=>fetch('/api/voice?id='+id);box.appendChild(b);}
function g(q){fetch('/api/gimbal?'+q);}
async function tick(){try{const r=await fetch('/api/state');const s=await r.json();
const w=await (await fetch('/api/weapons?limit=100')).json();
document.getElementById('state').textContent='安全检测: '+(s.safety.stage||'disabled')+' | 最近武器事件: '+w.length+'\\n'+JSON.stringify(s,null,2);}catch(e){}
 setTimeout(tick,500);}
tick();
</script></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "GuardWeb/1.0"

    def log_message(self, fmt, *args):  # 静音默认访问日志，避免刷屏
        pass

    # ---------- GET ----------
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/stream":
            self._stream()
        elif path == "/api/state":
            self._send_json(self.server.state_provider())
        elif path == '/api/weapons':
            query=parse_qs(parsed.query)
            try:limit=max(1,min(500,int(query.get('limit',['100'])[0])))
            except ValueError:
                self.send_error(400,'invalid limit');return
            review=query.get('review',['false'])[0].lower() in ('true','1','yes')
            self._send_json(self.server.weapons_provider(limit,review))
        elif path == "/api/gimbal":
            self._handle_gimbal(parse_qs(parsed.query))
        elif path == "/api/voice":
            self._handle_voice(parse_qs(parsed.query))
        else:
            self.send_error(404)

    def _send_bytes(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, payload) -> None:
        self._send_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _stream(self) -> None:
        import cv2

        camera = self.server.camera
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        while not self.server.stopping.is_set():
            frame = camera.latest()
            if frame is None:
                time.sleep(0.1)
                continue
            ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            if not ok:
                time.sleep(0.05)
                continue
            try:
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(buffer))
                self.wfile.write(buffer.tobytes())
                self.wfile.write(b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                return
            time.sleep(0.05)

    def _handle_gimbal(self, query) -> None:
        control = self.server.control
        mode = query.get("mode", ["pose"])[0]
        try:
            pan = float(query.get("pan", ["0"])[0])
            tilt = float(query.get("tilt", ["0"])[0])
        except ValueError:
            pan = tilt = 0.0
        if mode == "center":
            control.center()
        elif mode == "hold":
            control.hold()
        elif mode == 'stop':
            control.stop_tracking()
        elif mode == 'pulse':
            try:
                axis=int(query.get('axis',['1'])[0]);offset=int(query.get('offset_us',['0'])[0])
                duration=int(query.get('duration_ms',['120'])[0])
                if not control.calibration_pulse(axis,offset,duration):
                    raise ValueError('校准帧未成功写入串口')
            except ValueError as exc:
                self._send_json({'ok':False,'error':str(exc)});return
        elif mode == "jog":
            control.jog(pan, tilt)
        else:
            control.set_pose(pan, tilt, enable=True)
        self._send_json({"ok": True, "mode": mode, "pan": pan, "tilt": tilt})

    def _handle_voice(self, query) -> None:
        raw = query.get("id", [""])[0]
        try:
            cmd_id = int(raw, 0)
        except ValueError:
            self._send_json({"ok": False, "error": "id 非法"})
            return
        if cmd_id not in v4.BY_ID:
            self._send_json({"ok": False, "error": "未知命令"})
            return
        ok = self.server.control.send_voice(cmd_id)
        self._send_json({"ok": bool(ok), "name": v4.BY_ID[cmd_id]["name"]})


class GuardWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, camera, control, state_provider,weapons_provider=None) -> None:
        super().__init__(address, _Handler)
        self.camera = camera
        self.control = control
        self.state_provider = state_provider
        self.weapons_provider=weapons_provider or (lambda limit,review:[])
        self.stopping = threading.Event()


def state_snapshot(camera,control,app=None):
    snapshot=control.snapshot();safety=getattr(app,'safety',None)
    vision=getattr(app,'vision',None);v=vision.status() if vision else {}
    geometry={}
    reader=getattr(vision,'latest_tracking_sample',None)
    if callable(reader):
        entries,age,stale,seq,shape=reader()
        centers=[]
        if shape and min(shape)>0 and not stale:
            for entry in entries:
                x,y,w,h=entry.box;centers.append({'x':(x+w/2)/shape[1],'y':(y+h/2)/shape[0],
                                                'area':w*h/(shape[0]*shape[1])})
        geometry=dict(face_centers=centers,face_sample_age_ms=age,face_stale=stale,face_sequence=seq)
    return dict(camera=camera.stats(),gimbal=snapshot['gimbal'],voice=snapshot['voice'],
                tracking=snapshot['tracking'],tracking_info=snapshot.get('tracking_info',{}),
                vision=dict({k:v.get(k) for k in ('faces','detect_fps','detect_ms','analyzed_frames','ready','error')},**geometry),
                safety=safety.status() if safety else {'stage':'disabled','message':'not attached'})

def weapon_records(data,limit=100,review=False):
    rows=data.weapon_events(limit,review) if data else []
    return [{key:row.get(key) for key in ('event_id','event_time','kind','name','score','snap_path')} for row in rows]

def start_web_server(config: Config, camera, control, port: int = 8000,app=None) -> GuardWebServer:
    def state():
        return state_snapshot(camera,control,app)

    data=getattr(app,'data',None)
    if data is None:
        from app.services.data import DataFacade
        data=DataFacade(config)
    server = GuardWebServer(("0.0.0.0", port), camera, control, state,
                           lambda limit,review:weapon_records(data,limit,review))
    threading.Thread(target=server.serve_forever, name="webui", daemon=True).start()
    _ = config
    return server
