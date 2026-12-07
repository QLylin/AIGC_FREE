#!/usr/bin/env bash
# 构建镜像并按依赖顺序拉起服务。数据库迁移由 compose 的 migrate 服务前置执行。
set -euo pipefail

cd "$(dirname "$0")/.."

IMAGE_TAG="${IMAGE_TAG:-aigc-free:latest}"

if [[ ! -f .env ]]; then
    echo "缺少 .env，请先 cp .env.example .env 并填写配置" >&2
    exit 1
fi

# 提交接口会触发付费 AI 调用（单次最多约 61 次），无鉴权上线等于把余额暴露给公网
if ! grep -Eq '^API_KEYS=.+' .env; then
    echo "拒绝部署：.env 未配置 API_KEYS，接口将无鉴权。生产环境必须先设置密钥。" >&2
    exit 1
fi

docker build -t "$IMAGE_TAG" .
docker compose up -d --build
docker compose exec -T api alembic current

echo "部署完成：镜像 $IMAGE_TAG"
