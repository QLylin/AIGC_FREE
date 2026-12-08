"""对象存储抽象：本地目录与 S3 兼容实现共用一套「发布」接口。

为什么要有这一层：合成产物最终必须对**别的实例、别的进程**可见。本地目录实现
只能单机可见——多副本部署时用户请求落到另一个实例，拉成片就是 404，容器重建
更是直接丢片。

约定：只有**成片**需要发布。分镜图、视频片段、配音这些中间产物只在合成阶段
被同一个 worker 使用，发布出去只是徒增对象存储成本与垃圾。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Protocol, runtime_checkable

from app.config import Settings
from app.core.exceptions import AppError


def storage_error(message: str) -> AppError:
    return AppError(message, code="storage_error", status_code=502)


@runtime_checkable
class Storage(Protocol):
    """产物发布接口。`publish` 返回可长期访问的 URL。"""

    def publish(self, local_path: Path, name: str) -> str: ...

    def public_url(self, name: str) -> str: ...


class LocalStorage:
    """单机目录实现：文件本来就在 `LOCAL_STORAGE_DIR` 里，发布即返回媒体 URL。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = Path(settings.LOCAL_STORAGE_DIR)
        self.root.mkdir(parents=True, exist_ok=True)

    def publish(self, local_path: Path, name: str) -> str:
        source = Path(local_path)
        if not source.exists():
            raise storage_error(f"待发布产物不存在: {source}")

        target = self.root / name
        # compose 通常已经把文件写在目标位置；只有路径不同才复制，
        # 否则 shutil 会抛 SameFileError。
        if target.resolve() != source.resolve():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        return self.public_url(name)

    def public_url(self, name: str) -> str:
        prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")
        return f"{prefix}/{name}"


def build_storage(settings: Settings) -> Storage:
    if settings.STORAGE_BACKEND == "s3":
        from app.infra.s3_storage import S3Storage

        return S3Storage(settings)
    return LocalStorage(settings)
