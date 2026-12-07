FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# ffmpeg 提供合成与探测能力；fonts-noto-cjk 是 AI 生成标识中文 drawtext 的必要字体。
# 只装 ffmpeg 而不装中文字体时，drawtext 会因找不到字体直接失败，导致合成中断。
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fonts-noto-cjk \
        fontconfig \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

# 先拷依赖清单再装依赖，业务代码变更不会让依赖层缓存失效
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .

# 迁移脚本必须进镜像，否则容器里执行 alembic upgrade head 找不到 migrations 目录
COPY alembic.ini ./
COPY migrations ./migrations

RUN mkdir -p /app/storage

EXPOSE 8000

# 默认起 API；worker / beat / migrate 由 compose 覆盖 command。
# 没有 CMD 时单独 docker run 镜像会直接退出，排障时容易误判成镜像坏了。
CMD ["uvicorn", "app.api.routes:app", "--host", "0.0.0.0", "--port", "8000"]
