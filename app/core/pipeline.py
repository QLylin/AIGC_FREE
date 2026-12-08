"""主流程编排：唯一负责推进状态机的人。

services 不知道彼此存在；providers 不知道流程存在。所有串联在这里完成。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from app.core.exceptions import AppError
from app.domain.models import Scene, TaskStatus, VideoProject
from app.infra.bus import EventBus
from app.infra.logging_redaction import redact_known
from app.infra.storage import Storage
from app.services.audio import AudioService
from app.services.compose import ComposeService
from app.services.image import ImageService
from app.services.script import ScriptService
from app.services.subtitle import MIN_SCENE_SECONDS, SubtitleService
from app.services.video import VideoService

logger = logging.getLogger(__name__)

ShouldStop = Callable[[VideoProject], Awaitable[bool]]
ProjectSink = Callable[[VideoProject], Awaitable[None]]


class VideoPipeline:
    def __init__(
        self,
        script: ScriptService,
        image: ImageService,
        video: VideoService,
        audio: AudioService,
        compose: ComposeService,
        bus: EventBus,
        *,
        subtitle: SubtitleService | None = None,
        should_stop: ShouldStop | None = None,
        on_project_updated: ProjectSink | None = None,
        video_mode: str = "image2video",
        storage: Storage | None = None,
        storage_dir: str | Path | None = None,
    ) -> None:
        self.script = script
        self.image = image
        self.video = video
        self.audio = audio
        self.compose = compose
        self.bus = bus
        self.subtitle = subtitle
        self.should_stop = should_stop
        self.on_project_updated = on_project_updated
        self.video_mode = video_mode if video_mode in ("image2video", "text2video") else "image2video"
        # 产物发布：只在配置了对象存储时才动，本地模式保持原行为不变
        self.storage = storage
        self.storage_dir = Path(storage_dir or getattr(compose, "storage_dir", "."))

    async def _persist(self, project: VideoProject) -> None:
        if self.on_project_updated is not None:
            await self.on_project_updated(project)

    async def _transition(
        self,
        project: VideoProject,
        status: TaskStatus,
        progress: float,
        stage: str,
        message: str = "",
    ) -> None:
        project.status = status
        project.updated_at = datetime.now(UTC)
        await self.bus.publish(
            project_id=project.id,
            status=status.value,
            stage=stage,
            progress=progress,
            message=message,
        )
        await self._persist(project)

    async def _stopped(self, project: VideoProject) -> bool:
        """阶段之间检查取消信号；命中则落到 CANCELLED 并终止流程。"""
        if self.should_stop is None or not await self.should_stop(project):
            return False
        project.status = TaskStatus.CANCELLED
        project.updated_at = datetime.now(UTC)
        await self.bus.publish(
            project_id=project.id,
            status=TaskStatus.CANCELLED.value,
            stage="done",
            progress=0.0,
            message="任务已取消",
        )
        await self._persist(project)
        return True

    @staticmethod
    def _align_durations(scenes: list[Scene], durations: dict[int, float]) -> None:
        """用实测旁白时长覆盖分镜时长。

        视频片段时长由厂商按请求的秒数生成，所以这里改完必须还没开始生视频，
        否则字幕会超出画面。旁白比画面长时无法靠拉长视频补救（已生成），
        只能给画面留白——这也是把配音提前到生视频之前的原因。
        """
        for scene in scenes:
            measured = durations.get(scene.index)
            if measured is not None and measured > 0:
                scene.duration_seconds = max(MIN_SCENE_SECONDS, float(measured))

    async def _publish_output(self, project: VideoProject, url: str) -> str:
        """把成片发布到配置的存储，返回最终对外地址。

        只有成片需要发布：分镜图、视频片段、配音都是中间产物，只在合成阶段
        被本机 worker 读取，发布出去只是徒增对象存储成本和垃圾对象。

        boto3 是同步阻塞客户端，直接 await 会卡住事件循环——SSE 的心跳和
        状态推送都在同一个循环里，上传 6MB 期间前端会表现为「卡住」。
        """
        if self.storage is None:
            return url

        name = url.rsplit("/", 1)[-1]
        if not name:
            raise AppError("合成结果没有文件名，无法发布到对象存储", code="storage_error")

        local_path = self.storage_dir / name
        return await asyncio.to_thread(self.storage.publish, local_path, name)

    async def run(self, project: VideoProject) -> VideoProject:
        try:
            # 1. 脚本：主题 → N 个分镜
            if await self._stopped(project):
                return project
            await self._transition(project, TaskStatus.SCRIPTING, 0.05, "script", "正在拆分分镜")
            scenes = await self.script.build_storyboard(
                project.topic,
                style=project.style,
                scene_count=project.scene_count,
                seconds_per_scene=float(project.meta.get("seconds_per_scene", 5.0)),
            )
            project.scenes = scenes

            # 2. 生图：text2video 模式跳过，提示词直接进视频生成
            if await self._stopped(project):
                return project
            if self.video_mode == "image2video":
                await self._transition(project, TaskStatus.GENERATING_IMAGES, 0.15, "image", "正在生成分镜图")
                for i, scene in enumerate(scenes):
                    scene.image_url = (
                        await self.image.generate_all(
                            project.id,
                            [scene],
                            style=project.style,
                            aspect_ratio=project.aspect_ratio,
                        )
                    )[0].image_url
                    await self._transition(
                        project,
                        TaskStatus.GENERATING_IMAGES,
                        0.15 + 0.25 * (i + 1) / max(len(scenes), 1),
                        "image",
                        f"分镜 {i + 1}/{len(scenes)} 生图完成",
                    )
            else:
                logger.info("project %s uses text2video, skip image stage", project.id)

            # 3. 配音：必须先于生视频。
            #
            # TTS 接口只返回音频流、不返回时长，而分镜时长是 LLM 估的。先生成视频
            # 再按实测音频改时长，字幕就会超出画面；反过来先配音，就能用真实时长
            # 去请求视频——既保证字幕对齐，又不会为多出来的秒数白付钱。
            if await self._stopped(project):
                return project
            await self._transition(project, TaskStatus.GENERATING_AUDIO, 0.40, "audio", "正在生成旁白")
            # 音色取用户在前端选的值；为空则由 AudioService 用配置默认值
            requested_voice = str(project.meta.get("voice") or "").strip() or None
            await self.audio.generate_all(scenes, voice=requested_voice)

            durations = await self.audio.measure_durations(scenes)
            if durations:
                self._align_durations(scenes, durations)
                logger.info("project %s 分镜时长已按实测旁白对齐: %s", project.id, durations)

            # 4. 生视频：按模式选择图生视频或文生视频，时长取上一步对齐后的值
            if await self._stopped(project):
                return project
            generate = (
                self.video.generate_all
                if self.video_mode == "image2video"
                else self.video.generate_text_all
            )
            await self._transition(project, TaskStatus.GENERATING_VIDEOS, 0.50, "video", "正在生成视频片段")
            for i, scene in enumerate(scenes):
                updated = await generate([scene], aspect_ratio=project.aspect_ratio)
                scene.video_url = updated[0].video_url
                await self._transition(
                    project,
                    TaskStatus.GENERATING_VIDEOS,
                    0.50 + 0.35 * (i + 1) / max(len(scenes), 1),
                    "video",
                    f"分镜 {i + 1}/{len(scenes)} 生视频完成",
                )

            # 5. 合成
            if await self._stopped(project):
                return project
            await self._transition(project, TaskStatus.COMPOSING, 0.85, "compose", "正在合成成片")
            srt_path: Path | None = None
            if self.subtitle is not None:
                srt_path = self.subtitle.write_srt(project)
            project.output_url = await self.compose.compose(project, srt_path=srt_path)
            project.output_url = await self._publish_output(project, project.output_url)

            await self._transition(project, TaskStatus.COMPLETED, 1.0, "done", "生成完成")
            return project
        except Exception as exc:  # noqa: BLE001
            logger.exception("pipeline failed: %s", project.id)
            # 失败原文会同时进数据库、SSE 与接口响应，厂商异常里可能带请求 URL/密钥，
            # 必须在写出前打码，否则「密钥只在 .env」就形同虚设。
            detail = redact_known(str(exc))
            project.status = TaskStatus.FAILED
            project.error = detail
            project.updated_at = datetime.now(UTC)
            await self.bus.publish(
                project_id=project.id,
                status=TaskStatus.FAILED.value,
                stage="error",
                progress=0.0,
                message=detail,
            )
            await self._persist(project)
            return project
