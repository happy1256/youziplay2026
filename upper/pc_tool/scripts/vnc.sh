#!/usr/bin/env bash
# 把当前物理桌面（默认 :0）共享给 VNC。
# 适用场景：VNC 能连上、也能看到桌面，但上位机窗口死活不出来 —— 说明之前连的是"另一个会话"。
set -u

VNC_PORT="${VNC_PORT:-5900}"
DISPLAY_TARGET="${DISPLAY_TARGET:-:0}"

if ! command -v x11vnc >/dev/null 2>&1; then
    echo "未安装 x11vnc，先执行：sudo apt update && sudo apt install -y x11vnc"
    exit 1
fi

session_type="${XDG_SESSION_TYPE:-unknown}"
if [ "$session_type" = "wayland" ]; then
    echo "[警告] 当前是 Wayland 会话，x11vnc 无法抓取。"
    echo "       请注销后登录界面右下角齿轮选择 'Ubuntu on Xorg'，再运行本脚本。"
fi

if ! xdpyinfo -display "$DISPLAY_TARGET" >/dev/null 2>&1; then
    echo "[错误] $DISPLAY_TARGET 连不上。先确认桌面已登录，或改用 DISPLAY_TARGET=:1。"
    exit 2
fi

echo "把 $DISPLAY_TARGET 共享到 VNC 端口 $VNC_PORT（日志 ~/.x11vnc.log）"
x11vnc -display "$DISPLAY_TARGET" -auth guess -forever -shared -repeat -noxdamage \
       -rfbport "$VNC_PORT" -bg -o "$HOME/.x11vnc.log"

cat <<EOF

下一步：
  1) 在 VNC 客户端连接 <香橙派IP>:$VNC_PORT（例如 192.168.1.20:5900）
  2) 如果需要密码：x11vnc -storepasswd 后再加 -usepw 重启本脚本
  3) 想用浏览器直接看：sudo apt install -y novnc websockify
     websockify --web=/usr/share/novnc 6080 localhost:$VNC_PORT
     然后浏览器打开 http://<香橙派IP>:6080/vnc.html
  4) 图形界面完全不可用时：python3 app/main.py --headless --web 8000
EOF
