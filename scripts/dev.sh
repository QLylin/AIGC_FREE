#!/usr/bin/env bash
# 本地开发：起依赖服务、API、前端；按需起 Celery worker。
set -euo pipefail

cd "$(dirname "$0")/.."

# VS Code 任务可显式指定解释器，避免系统 PATH 里选到没装依赖的 Python/npm
PYTHON_BIN="${PYTHON_BIN:-python}"
NPM_BIN="${NPM_BIN:-npm}"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "已生成 .env，请按需填入 API Key"
fi

# Windows 上 winget 安装后 PATH 常要重启 shell 才生效，这里自动定位 ffmpeg。
if ! command -v ffmpeg >/dev/null 2>&1; then
  for candidate in "$LOCALAPPDATA"/Microsoft/WinGet/Packages/Gyan.FFmpeg_*/ffmpeg-*/bin/ffmpeg.exe; do
    if [ -x "$candidate" ]; then
      export FFMPEG_BINARY="$candidate"
      echo "ffmpeg: $candidate"
      break
    fi
  done
  if [ -z "${FFMPEG_BINARY:-}" ]; then
    echo "警告：未找到 ffmpeg，合成阶段会失败" >&2
  fi
fi

# 没有 API Key 时切到本地 demo Provider，用 ffmpeg 生成占位素材跑通全链路。
if [ -z "${OPENAI_API_KEY:-}" ] && ! grep -qE '^OPENAI_API_KEY=.+' .env; then
  export LLM_PROVIDER=demo IMAGE_PROVIDER=demo VIDEO_PROVIDER=demo TTS_PROVIDER=demo
  echo "未配置 API Key，使用本地 demo Provider（占位素材，非 AI 生成）"
fi

if [ "${START_INFRA:-1}" = "1" ]; then
  if docker info >/dev/null 2>&1; then
    docker compose up -d postgres redis
  else
    echo "Docker 守护进程未运行，跳过 postgres/redis（当前默认为 memory 模式）"
  fi
fi

"$PYTHON_BIN" -m uvicorn app.api.routes:app --reload --host 0.0.0.0 --port 8000 &
API_PID=$!
trap 'kill "$API_PID" 2>/dev/null || true' EXIT

if [ "${QUEUE_BACKEND:-memory}" = "celery" ]; then
  "$PYTHON_BIN" -m celery -A app.workers.celery_app:celery_app worker --loglevel=info &
  WORKER_PID=$!
  trap 'kill "$API_PID" "$WORKER_PID" 2>/dev/null || true' EXIT
fi

(cd frontend && "$NPM_BIN" run dev)
