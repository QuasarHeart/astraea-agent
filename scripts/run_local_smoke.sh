#!/usr/bin/env bash
set -euo pipefail

ENTRY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKSPACE="$(cd "$ENTRY/.." && pwd)"
PLE_ROOT="$WORKSPACE/ple"
TASKS_ROOT="$WORKSPACE/ple-dev-tasks/tasks"
ENV_FILE="${ENV_FILE:-$WORKSPACE/local.env}"
TASK_ID="${TASK_ID:-data-center-site-model}"
RUN_DIR="$WORKSPACE/runs/${TASK_ID}-smoke-$(date +%Y%m%d-%H%M%S)"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "缺少环境文件: $ENV_FILE" >&2
  exit 1
fi
if [[ ! -d "$TASKS_ROOT/$TASK_ID" ]]; then
  echo "本地任务不存在: $TASKS_ROOT/$TASK_ID" >&2
  exit 1
fi

set -a
source "$ENV_FILE"
set +a

if [[ -z "${MODEL_BASE_URL:-}" || -z "${MODEL_API_KEY:-}" ]]; then
  echo "请在 $ENV_FILE 填写 MODEL_BASE_URL 和 MODEL_API_KEY。" >&2
  exit 1
fi
if [[ "$MODEL_BASE_URL" == *your-* || "$MODEL_API_KEY" == *your-* ]]; then
  echo "请先把 $ENV_FILE 中的占位符替换为真实值。" >&2
  exit 1
fi
if [[ "$MODEL_BASE_URL" != http://* && "$MODEL_BASE_URL" != https://* ]]; then
  echo "MODEL_BASE_URL 必须是 http:// 或 https:// 地址。" >&2
  exit 1
fi

export PYTHONPATH="$PLE_ROOT${PYTHONPATH:+:$PYTHONPATH}"

echo "任务: $TASK_ID"
echo "输出目录: $RUN_DIR"

conda run -n kaggle python "$PLE_ROOT/eval/run.py" "$ENTRY" \
  --env-file "$ENV_FILE" \
  --model-base-url "$MODEL_BASE_URL" \
  --tasks-dir "$TASKS_ROOT" \
  --tasks "$TASK_ID" \
  --trials 1 \
  --attempts 1 \
  --no-export \
  --rebuild \
  --out "$RUN_DIR"
