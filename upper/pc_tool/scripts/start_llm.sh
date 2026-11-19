#!/usr/bin/env bash
# Start a local llama.cpp server for the voice-dialog path.
#
# This script NEVER fails the app: if llama-server or a model is missing it prints
# exactly what to install and exits 0. The upper computer keeps running with the
# rule-based quick replies (app/services/llm.py degrades on its own).
#
# Verified facts on this board (2026-10-24):
#   /opt/llama.cpp exists but llama-server was NOT built; no .gguf weights present;
#   ports 8080 / 11434 are not listening -> the app currently runs rule-only.
#
# Usage:
#   bash scripts/start_llm.sh                       # use defaults below
#   MODEL=/root/models/qwen2.5-1.5b-instruct-q4_k_m.gguf bash scripts/start_llm.sh
#   PORT=8080 THREADS=3 bash scripts/start_llm.sh
set -u

PORT="${PORT:-8080}"
THREADS="${THREADS:-3}"          # 3-core box: more threads than cores just thrashes
CTX="${CTX:-2048}"
BIN="${LLAMA_SERVER:-$(command -v llama-server || true)}"
LLAMA_DIR="${LLAMA_DIR:-/opt/llama.cpp}"

# Candidate model locations (override with MODEL=...)
MODEL="${MODEL:-}"
if [ -z "${MODEL}" ]; then
  for candidate in \
      "/root/models/qwen2.5-1.5b-instruct-q4_k_m.gguf" \
      "/root/models/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf" \
      "${LLAMA_DIR}/models/qwen2.5-1.5b-instruct-q4_k_m.gguf" \
      "${LLAMA_DIR}/models/qwen2.5-0.5b-instruct-q4_k_m.gguf" \
      "${LLAMA_DIR}/models/qwen3-0.6b-q4_k_m.gguf" \
      ./models/qwen2.5-1.5b-instruct-q4_k_m.gguf; do
    if [ -f "${candidate}" ]; then MODEL="${candidate}"; break; fi
  done
fi

echo "== Local LLM launcher =="
echo "port=$PORT threads=$THREADS ctx=$CTX"
echo "binary=${BIN:-<not found>}"
echo "model =${MODEL:-<not found>}"

if [ -z "${BIN}" ] && [ -x "${LLAMA_DIR}/build/bin/llama-server" ]; then
  BIN="${LLAMA_DIR}/build/bin/llama-server"
fi

if [ -z "${BIN}" ] || [ ! -x "${BIN}" ]; then
  cat <<'EOF'
[skip] llama-server not built. The app keeps running with rule-based replies.

Build it (one-off, ~10-20 min on this 3-core box):
  sudo apt-get install -y cmake build-essential git
  cd /opt/llama.cpp
  cmake -B build -DGGML_NATIVE=ON -DCMAKE_BUILD_TYPE=Release
  cmake --build build -j3 --target llama-server
  # binary lands at /opt/llama.cpp/build/bin/llama-server
Rough size/time: sources ~35MB, build dir ~400MB, peak RAM ~2GB.
EOF
  exit 0
fi

if [ -z "${MODEL}" ] || [ ! -f "${MODEL}" ]; then
  cat <<'EOF'
[skip] no GGUF model found. The app keeps running with rule-based replies.

Download one (recommended first):
  Qwen2.5-1.5B-Instruct-Q4_K_M.gguf   ~1.0 GB
    https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF
  Smaller / faster alternatives:
    Qwen2.5-0.5B-Instruct-Q4_K_M.gguf  ~0.4 GB
    Qwen3-0.6B-Q4_K_M.gguf             ~0.4 GB
Save to /root/models/ and re-run this script (or pass MODEL=/path/to.gguf).
EOF
  exit 0
fi

if command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ":${PORT} "; then
  echo "[info] port ${PORT} already listening; assuming a server is up."
  exit 0
fi

echo "[run] starting llama-server ..."
exec "${BIN}" \
  --model "${MODEL}" \
  --host 127.0.0.1 \
  --port "${PORT}" \
  --threads "${THREADS}" \
  --ctx-size "${CTX}" \
  --no-webui 2>/dev/null || \
exec "${BIN}" --model "${MODEL}" --host 127.0.0.1 --port "${PORT}" --threads "${THREADS}" --ctx-size "${CTX}"
