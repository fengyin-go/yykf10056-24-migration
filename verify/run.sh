#!/usr/bin/env bash
# 任务场景端到端核对：自动用独立临时数据库启动后端，跑完 A/B/C 三个相位的
# 全部断言，并把《实收单位转换核对联》落盘到 verify/out/。
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
if [ -x /workspace/backend/.venv/bin/python ]; then
  echo "[run.sh] 使用后端虚拟环境启动 uvicorn（脚本本身仅用标准库）"
fi

exec "$PYTHON" -I verify/scenario_check.py "$@"
