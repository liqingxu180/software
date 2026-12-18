#!/usr/bin/env bash
# StudyFlow 后端启动（Linux / macOS）—— 等价于仓库根的 run_backend.cmd
#
#   ./deploy/run_server.sh
#   PORT=8123 ./deploy/run_server.sh
#   STUDYFLOW_BAILIAN_KEY=sk-xxx ./deploy/run_server.sh
set -euo pipefail

cd "$(dirname "$0")/.."            # 回到仓库根

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"

# 找 python（优先 python3）
PY=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then PY="$cand"; break; fi
done
if [ -z "$PY" ]; then
  echo "[ERROR] 找不到 python3/python（需要 Python 3.9+）" >&2
  exit 1
fi
# M3（审核）：光有 python 不够，版本也要 ≥3.9
if ! "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "[ERROR] $PY 版本过低，需要 Python 3.9+" >&2
  exit 1
fi

echo "============================================================"
echo " StudyFlow backend starting ..."
echo "============================================================"
echo "   Local URL : http://127.0.0.1:${PORT}"
echo "   Health    : http://127.0.0.1:${PORT}/health"

# 打印本机局域网 IP（Android 真机要填这个）
if command -v hostname >/dev/null 2>&1; then
  for ip in $(hostname -I 2>/dev/null || true); do
    case "$ip" in
      *.*) echo "   LAN       : http://${ip}:${PORT}" ;;
    esac
  done
fi

echo "   Key check :"
[ -n "${STUDYFLOW_TOKENPLAN_KEY:-}" ] && echo "      STUDYFLOW_TOKENPLAN_KEY is set"
[ -n "${STUDYFLOW_BAILIAN_KEY:-}" ] && echo "      STUDYFLOW_BAILIAN_KEY is set"
[ -n "${DASHSCOPE_API_KEY:-}" ] && echo "      DASHSCOPE_API_KEY is set"
if [ -z "${STUDYFLOW_TOKENPLAN_KEY:-}${STUDYFLOW_BAILIAN_KEY:-}${DASHSCOPE_API_KEY:-}" ]; then
  echo "      NO KEY - local/degraded mode (no cloud AI; never 500, never fake recognition)"
fi
echo "   Press Ctrl+C to stop."
echo "============================================================"

exec "$PY" backend/server.py
