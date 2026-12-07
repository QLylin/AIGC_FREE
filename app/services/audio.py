"""配音服务：旁白 TTS。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

from app.domain.models import Scene
from app.providers.base import TTSProvider
from app.services.media_probe import MediaProbeError, probe_duration_async

logger = logging.getLogger(__name__)


class AudioService:
    """旁白合成。

    关于 BGM：早期文档提到「旁白 TTS + 可选 BGM」，但 BGM 从未实现，
    也没有对应配置项。文档与实现不一致会误导使用者，这里直接去掉该说法。
    要加背景音乐需要新增素材来源与混音策略，不在当前范围内。
    """

    def __init__(
        self,
        provider: TTSProvider,
        *,
        voice: str = "zh-CN-XiaoxiaoNeural",
        storage_dir: str | Path = "./storage",
        media_prefix: str = "/media",
        ffprobe_binary: str = "ffprobe",
    ) -> None:
        self.provider = provider
        self.voice = voice
        self.storage_dir = Path(storage_dir)
        self.media_prefix = media_prefix.rstrip("/")
        self.ffprobe_binary = ffprobe_binary

    async def generate_all(self, scenes: Sequence[Scene], *, voice: str | None = None) -> list[Scene]:
        """为每个分镜合成旁白。

        `voice` 允许按项目覆盖构造时传入的默认音色——前端下拉框的选择必须真的生效，
        否则那个控件只是装饰。
        """
        resolved_voice = voice or self.voice

        async def one(scene: Scene) -> Scene:
            if not scene.narration.strip():
                return scene
            # 重试由 Provider 负责，服务层不叠加（否则重试次数会相乘）
            result = await self.provider.synthesize(scene.narration, voice=resolved_voice)
            scene.audio_url = result.url
            return scene

        return list(await asyncio.gather(*(one(s) for s in scenes)))

    async def measure_durations(self, scenes: Sequence[Scene]) -> dict[int, float]:
        """实测每段旁白的真实时长。

        TTS 接口只返回音频流，不返回时长。分镜时长是 LLM 估的，偏差会让字幕
        与旁白错位：预估偏短时字幕提前消失、下一句旁白压上来爆音；偏长时留白。
        """
        durations: dict[int, float] = {}

        async def one(scene: Scene) -> None:
            if not scene.audio_url:
                return
            path = self._local_path(scene.audio_url)
            if path is None:
                logger.warning("旁白文件不在本地，跳过时长探测: %s", scene.audio_url)
                return
            try:
                durations[scene.index] = await probe_duration_async(
                    path, ffprobe_binary=self.ffprobe_binary
                )
            except MediaProbeError as exc:
                # 探测失败不该让整条流水线挂掉，退回用 LLM 预估时长
                logger.warning("分镜 %s 旁白时长探测失败: %s", scene.index, exc)

        await asyncio.gather(*(one(scene) for scene in scenes))
        return durations

    def _local_path(self, url: str) -> Path | None:
        prefix = f"{self.media_prefix}/"
        if url.startswith(prefix):
            candidate = self.storage_dir / url[len(prefix) :]
            return candidate if candidate.is_file() else None
        candidate = Path(url)
        return candidate if candidate.is_file() else None
