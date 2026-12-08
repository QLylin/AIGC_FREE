"""对象存储发布：本地透明、S3 真上传、产物地址必须长期有效。

这层过去是死代码（`storage.py` / `s3_storage.py` 零引用），配了
`STORAGE_BACKEND=s3` 也只是写本地盘、文档却写着"生产用 s3"。
这里锁住三件事：
1. 本地模式的 `publish` 必须是透明的，不能改变原有 URL 形态；
2. s3 模式真的调上传，且 key 带前缀；
3. 对外地址只能来自 `MEDIA_URL_PREFIX`——预签名 URL 会过期，不能存库。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.core.exceptions import AppError
from app.domain.models import TaskStatus, VideoProject
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository
from app.infra.s3_storage import S3Storage
from app.infra.storage import LocalStorage, Storage, build_storage
from tests.conftest import build_stub_pipeline

# ---------------- 本地实现 ----------------


def test_local_storage_publishes_in_place(tmp_path: Path) -> None:
    settings = Settings(LOCAL_STORAGE_DIR=str(tmp_path), MEDIA_URL_PREFIX="/media")
    storage = LocalStorage(settings)
    video = tmp_path / "abc.mp4"
    video.write_bytes(b"x")

    url = storage.publish(video, "abc.mp4")

    assert url == "/media/abc.mp4"
    assert video.exists()


def test_local_storage_copies_when_source_is_elsewhere(tmp_path: Path) -> None:
    settings = Settings(LOCAL_STORAGE_DIR=str(tmp_path / "storage"), MEDIA_URL_PREFIX="/media")
    storage = LocalStorage(settings)
    elsewhere = tmp_path / "tmp" / "abc.mp4"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"payload")

    url = storage.publish(elsewhere, "abc.mp4")

    assert url == "/media/abc.mp4"
    assert (tmp_path / "storage" / "abc.mp4").read_bytes() == b"payload"


def test_local_storage_rejects_missing_source(tmp_path: Path) -> None:
    settings = Settings(LOCAL_STORAGE_DIR=str(tmp_path), MEDIA_URL_PREFIX="/media")

    with pytest.raises(AppError) as excinfo:
        LocalStorage(settings).publish(tmp_path / "nope.mp4", "nope.mp4")

    assert excinfo.value.code == "storage_error"


def test_build_storage_defaults_to_local(tmp_path: Path) -> None:
    storage = build_storage(
        Settings(LOCAL_STORAGE_DIR=str(tmp_path), MEDIA_URL_PREFIX="/media")
    )

    assert isinstance(storage, LocalStorage)
    assert isinstance(storage, Storage), "实现必须满足协议，否则装配处会静默走错分支"


# ---------------- S3 实现 ----------------


class _FakeS3Client:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, str, str]] = []

    def upload_file(self, src: str, bucket: str, key: str) -> None:
        self.uploads.append((src, bucket, key))


def _s3_settings(**overrides: Any) -> Settings:
    base = {
        "STORAGE_BACKEND": "s3",
        "S3_BUCKET": "aigc-bucket",
        "S3_KEY_PREFIX": "media",
        "MEDIA_URL_PREFIX": "https://cdn.example.com",
    }
    base.update(overrides)
    return Settings(**base)


def test_s3_publish_uploads_with_prefix_and_returns_cdn_url(tmp_path: Path) -> None:
    client = _FakeS3Client()
    storage = S3Storage(_s3_settings(), client=client)
    video = tmp_path / "abc.mp4"
    video.write_bytes(b"x")

    url = storage.publish(video, "abc.mp4")

    assert client.uploads == [(str(video), "aigc-bucket", "media/abc.mp4")]
    assert url == "https://cdn.example.com/media/abc.mp4"


def test_s3_key_prefix_can_be_empty(tmp_path: Path) -> None:
    client = _FakeS3Client()
    storage = S3Storage(_s3_settings(S3_KEY_PREFIX=""), client=client)
    video = tmp_path / "abc.mp4"
    video.write_bytes(b"x")

    storage.publish(video, "abc.mp4")

    assert client.uploads[0][2] == "abc.mp4"


def test_s3_requires_bucket() -> None:
    with pytest.raises(AppError):
        S3Storage(Settings(STORAGE_BACKEND="s3", S3_BUCKET=""), client=_FakeS3Client())


def test_s3_public_url_must_not_be_presigned() -> None:
    """预签名 URL 一小时就过期，存进 DB 后用户第二天点开是 403。"""
    storage = S3Storage(_s3_settings(MEDIA_URL_PREFIX="/media"), client=_FakeS3Client())

    with pytest.raises(AppError) as excinfo:
        storage.public_url("media/abc.mp4")

    assert "MEDIA_URL_PREFIX" in str(excinfo.value)


def test_s3_upload_failure_becomes_storage_error(tmp_path: Path) -> None:
    class _Broken:
        def upload_file(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("network down")

    storage = S3Storage(_s3_settings(), client=_Broken())
    video = tmp_path / "abc.mp4"
    video.write_bytes(b"x")

    with pytest.raises(AppError) as excinfo:
        storage.publish(video, "abc.mp4")

    assert excinfo.value.code == "storage_error"


# ---------------- 流水线集成 ----------------


class _RecordingStorage:
    def __init__(self, url: str = "https://cdn.example.com/media/out.mp4") -> None:
        self.published: list[Path] = []
        self._url = url

    def publish(self, local_path: Path, name: str) -> str:
        self.published.append(Path(local_path))
        return self._url

    def public_url(self, name: str) -> str:
        return self._url


async def test_pipeline_publishes_final_output_only(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
) -> None:
    recorder = _RecordingStorage()
    pipeline = build_stub_pipeline(repository, bus, settings, storage=recorder)  # type: ignore[arg-type]
    project = VideoProject(topic="发布测试", scene_count=1)
    await repository.create(project)

    result = await pipeline.run(project)

    assert result.status == TaskStatus.COMPLETED
    assert result.output_url == "https://cdn.example.com/media/out.mp4"
    # 只有成片发布；分镜图/片段/配音是中间产物，不该进对象存储
    assert len(recorder.published) == 1
    assert recorder.published[0].name == f"{project.id}.mp4"


async def test_pipeline_keeps_local_url_without_storage(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
) -> None:
    pipeline = build_stub_pipeline(repository, bus, settings)
    project = VideoProject(topic="本地模式", scene_count=1)
    await repository.create(project)

    result = await pipeline.run(project)

    assert result.status == TaskStatus.COMPLETED
    assert result.output_url == f"/media/{project.id}.mp4"
