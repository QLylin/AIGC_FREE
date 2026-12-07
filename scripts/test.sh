#!/usr/bin/env bash
# 一键跑后端与前端检查；前端依赖缺失时跳过前端部分。
set -euo pipefail

cd "$(dirname "$0")/.."

python -m compileall -q app tests
ruff check app tests
pytest -q

if [ -d frontend/node_modules ]; then
  (cd frontend && npm run typecheck && npm test && npm run build)
else
  echo "跳过前端检查：frontend/node_modules 不存在，先执行 npm ci"
fi
