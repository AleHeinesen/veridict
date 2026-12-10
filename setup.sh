#!/usr/bin/env bash
# 一次性初始化：Python venv + veridrop/lmfpd + ccfingerprint 的 node 依赖
set -euo pipefail
cd "$(dirname "$0")"

find_python() {
  for cand in "${PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3 \
              "$HOME/.local/bin/python3.12" /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    [ -n "$cand" ] || continue
    if command -v "$cand" >/dev/null 2>&1 || [ -x "$cand" ]; then
      if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        echo "$cand"; return 0
      fi
    fi
  done
  return 1
}

PYTHON="$(find_python)" || {
  echo "找不到 Python 3.10+。装一个（brew install python@3.12），或用 PYTHON=/path/to/python3 ./setup.sh 指定" >&2
  exit 1
}
echo "使用 Python: $PYTHON ($("$PYTHON" -V 2>&1))"

[ -d .venv ] || "$PYTHON" -m venv .venv
./.venv/bin/python -m pip install -q --upgrade pip
./.venv/bin/python -m pip install -q -e tools/veridrop lmfpd
echo "[1/2] Python 依赖就绪（veridrop / lmfpd）"

if command -v pnpm >/dev/null 2>&1; then
  ( cd tools/ccfingerprint && pnpm install --silent )
elif command -v npm >/dev/null 2>&1; then
  ( cd tools/ccfingerprint && npm install --silent )
else
  echo "[2/2] 跳过：没找到 pnpm/npm。ccfingerprint 需要 Node 20+，其余三路不受影响"
fi
command -v node >/dev/null 2>&1 && echo "[2/2] Node 依赖就绪（ccfingerprint）" || true

cat <<'MSG'

初始化完成。试跑一条命令：

  ./veridict --base-url https://your-relay.example.com --model claude-opus-5-5 \
              --key sk-xxx

先确认模型名可用（渠道多半有自定义后缀）：

  ./veridict --list-models --base-url https://your-relay.example.com --key sk-xxx
MSG
