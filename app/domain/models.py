"""领域模型：不依赖 FastAPI / Celery / 任何厂商 SDK。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4


class TaskStatus(StrEnum):
    PENDING = "pending"
    SCRIPTING = "scripting"
    GENERATING_IMAGES = "generating_images"
    GENERATING_VIDEOS = "generating_videos"
    GENERATING_AUDIO = "generating_audio"
    COMPOSING = "composing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Scene:
    """一个分镜：脚本/图片/视频/音频的最小单元。"""

    index: int
    narration: str
    image_prompt: str
    motion_prompt: str
    duration_seconds: float = 5.0
    image_url: str | None = None
    video_url: str | None = None
    audio_url: str | None = None

    def is_visual_ready(self) -> bool:
        return bool(self.image_url and self.video_url)


@dataclass
class VideoProject:
    """一次视频生成任务。"""

    id: str = field(default_factory=lambda: uuid4().hex)
    topic: str = ""
    style: str = "cinematic"
    aspect_ratio: str = "16:9"
    # 默认 2 而不是 5：一次任务的分镜数直接等于付费视频调用次数，
    # 默认值开得大，演示一遍就是 5 段视频的钱。
    scene_count: int = 2
    status: TaskStatus = TaskStatus.PENDING
    scenes: list[Scene] = field(default_factory=list)
    output_url: str | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    meta: dict[str, Any] = field(default_factory=dict)
    # 任务归属：用于隔离不同调用方的任务，防止越权读取。None 表示历史数据/未启用鉴权。
    owner_id: str | None = None
