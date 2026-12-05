#!/usr/bin/env bash
# 启动上位机：自动挑解释器 + 自动挑一个能连上的 X 显示。
#
# 解决的两个现象：
#  1) VNC 里能看到桌面但程序窗口不出来 —— DISPLAY/XAUTHORITY 与实际会话不匹配；
#     现在用 xdpyinfo 逐个探测 :0/:1/...，结果写 logs/start.log。
#  2) 画面空白 + “module 'cv2' has no attribute 'data'” —— 终端里的 python3 是
#     /usr/bin/python3（apt 版 opencv 4.5.4 只有裸 .so，且没装 Pillow）。
#     现在按“能用 cv2+PIL+tkinter+serial”挑选解释器，并打印选中的那个。
set -u

APP_DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
LOG_DIR="$APP_DIR/logs"
LOG="$LOG_DIR/start.log"
mkdir -p "$LOG_DIR"

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }

# ---------- 选解释器 ----------
has_deps() {
    "$1" - <<'PY' >/dev/null 2>&1
import importlib, sys
need = {"cv2": None, "PIL": None, "tkinter": None}
for name in need:
    importlib.import_module(name)
try:
    import serial  # noqa: F401
except Exception:
    pass
sys.exit(0)
PY
}

pick_python() {
    if [ -n "${GUARD_PYTHON:-}" ]; then echo "$GUARD_PYTHON"; return 0; fi
    for candidate in \
        "$APP_DIR/.venv/bin/python" \
        /usr/local/miniconda3/bin/python3 \
        /usr/bin/python3 \
        "$(command -v python3 || true)"; do
        [ -n "$candidate" ] && [ -x "$candidate" ] || continue
        if has_deps "$candidate"; then echo "$candidate"; return 0; fi
    done
    echo "$(command -v python3 || echo /usr/bin/python3)"
}

# DENSEFACE_V1: select the isolated environment only when dense recognition is enabled.
if [ -f "$APP_DIR/denseface.json" ] && /usr/local/miniconda3/bin/python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("enabled", False) else 1)' "$APP_DIR/denseface.json"; then
    DENSE_PYTHON="$APP_DIR/../runtime/denseface-venv/bin/python3"
    if [ -z "${GUARD_PYTHON:-}" ] && [ -x "$DENSE_PYTHON" ]; then export GUARD_PYTHON="$DENSE_PYTHON"; fi
fi
PYTHON_BIN="$(pick_python)"
log "使用解释器：$PYTHON_BIN ($("$PYTHON_BIN" -V 2>&1))"

if ! "$PYTHON_BIN" -c "import serial" >/dev/null 2>&1; then
    log "警告：当前解释器没有 pyserial，语音串口链路会用不了"
    log "      修复：$PYTHON_BIN -m pip install pyserial"
fi
if ! "$PYTHON_BIN" -c "import cv2, PIL" >/dev/null 2>&1; then
    log "警告：当前解释器缺少 cv2/PIL，预览与人脸检测不可用"
    log "      修复：$PYTHON_BIN -m pip install opencv-python Pillow"
fi

# ---------- 选显示 ----------
pick_display() {
    if [ -n "${FORCE_DISPLAY:-}" ]; then echo "$FORCE_DISPLAY"; return 0; fi
    if [ -n "${DISPLAY:-}" ] && xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
        echo "$DISPLAY"; return 0
    fi
    for sock in /tmp/.X11-unix/X*; do
        [ -e "$sock" ] || continue
        candidate=":$(basename "$sock" | sed 's/^X//')"
        if xdpyinfo -display "$candidate" >/dev/null 2>&1; then
            echo "$candidate"; return 0
        fi
    done
    return 1
}

DISPLAY_FOUND="$(pick_display || true)"
if [ -z "$DISPLAY_FOUND" ]; then
    log "找不到可用的图形会话。可选方案："
    log "  1) 接 HDMI 显示器与键盘鼠标直接运行本脚本"
    log "  2) 在桌面会话里启动 x11vnc：bash scripts/vnc.sh"
    log "  3) 起独立 VNC 会话：vncserver :1 -geometry 1280x800，然后 FORCE_DISPLAY=:1 再跑本脚本"
    log "  4) 完全无桌面：$PYTHON_BIN app/main.py --headless --web 8000 后用浏览器打开"
    exit 3
fi

export DISPLAY="$DISPLAY_FOUND"
if [ -z "${XAUTHORITY:-}" ]; then
    for candidate in "$HOME/.Xauthority" "/run/user/$(id -u)/gdm/Xauthority" "/home/*/.Xauthority"; do
        if [ -f "$candidate" ]; then export XAUTHORITY="$candidate"; break; fi
    done
fi
log "使用 DISPLAY=$DISPLAY XAUTHORITY=${XAUTHORITY:-<未设置>}"

cd "$APP_DIR" || exit 1
# 注意：不要把 stderr 重定向进 logs/app.log，否则每条日志会写两遍（文件 handler + stderr）
# Use updated source; old frozen binaries still contain C30D control.
exec "$PYTHON_BIN" "$APP_DIR/app/main.py" "$@"
