from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel, Field

from app.domain.models import Scene, VideoProject

# 允许的音色白名单。音色名会原样发给 TTS 厂商，不能让客户端任意传值：
# 既避免把非法值送到厂商侧浪费一次付费调用，也避免参数注入。
# 增删音色时需同步前端 TaskForm 的 VOICE_OPTIONS。
ALLOWED_VOICES = frozenset(
    {
        "zh-CN-XiaoxiaoNeural",
        "zh-CN-YunxiNeural",
        "en-US-AriaNeural",
    }
)


class CreateVideoRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=1000, description="视频主题或提示词")
    style: str = Field(default="cinematic", max_length=64)
    # 默认 2：分镜数 = 付费视频调用次数，默认值开大会直接放大账单。
    # le=20 只是防离谱值的硬约束，真正的业务上限是配置里的 MAX_SCENE_COUNT。
    scene_count: int = Field(default=2, ge=1, le=20)
    aspect_ratio: str = Field(default="16:9", max_length=16)
    voice: str = Field(default="zh-CN-XiaoxiaoNeural", max_length=64)

    def resolved_voice(self) -> str:
        """不在白名单时回退到默认音色，而不是把非法值发给厂商。"""
        return self.voice if self.voice in ALLOWED_VOICES else "zh-CN-XiaoxiaoNeural"

    def fingerprint(self) -> str:
        """请求体指纹，用于识别「同一个 Idempotency-Key 换了内容」。

        取回退后的音色：非法音色会被统一成默认值，两者对厂商是同一个请求，
        不该因此判成冲突。字段排序固定，避免字典序影响结果。
        """
        payload = json.dumps(
            {
                "topic": self.topic,
                "style": self.style,
                "scene_count": self.scene_count,
                "aspect_ratio": self.aspect_ratio,
                "voice": self.resolved_voice(),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SceneResponse(BaseModel):
    index: int
    narration: str
    image_prompt: str
    motion_prompt: str
    duration_seconds: float
    image_url: str | None = None
    video_url: str | None = None
    audio_url: str | None = None

    @classmethod
    def from_scene(cls, scene: Scene) -> SceneResponse:
        return cls(
            index=scene.index,
            narration=scene.narration,
            image_prompt=scene.image_prompt,
            motion_prompt=scene.motion_prompt,
            duration_seconds=scene.duration_seconds,
            image_url=scene.image_url,
            video_url=scene.video_url,
            audio_url=scene.audio_url,
        )


class VideoResponse(BaseModel):
    id: str
    status: str
    topic: str
    style: str
    scene_count: int
    output_url: str | None = None
    error: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    scenes: list[SceneResponse] = Field(default_factory=list)

    @classmethod
    def from_project(cls, project: VideoProject) -> VideoResponse:
        return cls(
            id=project.id,
            status=project.status.value,
            topic=project.topic,
            style=project.style,
            scene_count=project.scene_count,
            output_url=project.output_url,
            error=project.error,
            created_at=project.created_at.isoformat(),
            updated_at=project.updated_at.isoformat(),
            scenes=[SceneResponse.from_scene(scene) for scene in project.scenes],
        )


class VideoListResponse(BaseModel):
    items: list[VideoResponse]
    total: int
