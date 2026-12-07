"""对象存储抽象：本地目录实现，接口与 s3_storage.S3Storage 对齐。"""

from __future__ import annotations

import shutil
from pathlib import Path

from app.config import Settings


class Storage:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = Path(settings.LOCAL_STORAGE_DIR)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, src: str | Path, name: str) -> str:
        """把本地文件归档到存储目录，返回存储内的 key。"""
        dst = self.root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return name

    def save_local(self, src: str, name: str) -> str:
        """兼容旧调用：返回本地绝对路径。"""
        self.save(src, name)
        return str(self.root / name)

    def local_path(self, name: str) -> Path:
        return self.root / name

    def public_url(self, name: str) -> str:
        """返回前端可访问的 URL；生产环境可换成 CDN 前缀。"""
        prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")
        return f"{prefix}/{name}"
