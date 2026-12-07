"""字幕：SRT 生成与时间轴对齐。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from app.domain.models import Scene, VideoProject

MIN_SCENE_SECONDS = 1.0


class SubtitleService:
    def __init__(self, storage_dir: str | Path = "./storage") -> None:
        self.storage_dir = Path(storage_dir)

    def build_srt(self, scenes: Sequence[Scene]) -> str:
        """按分镜顺序与时长生成 SRT 文本。"""
        blocks: list[str] = []
        cursor = 0.0
        for position, scene in enumerate(scenes, start=1):
            end = cursor + scene.duration_seconds
            blocks.append(
                f"{position}\n{self._timestamp(cursor)} --> {self._timestamp(end)}\n{scene.narration}\n"
            )
            cursor = end
        return "\n".join(blocks)

    def write_srt(self, project: VideoProject, *, filename: str | None = None) -> Path:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        path = self.storage_dir / (filename or f"{project.id}.srt")
        path.write_text(self.build_srt(project.scenes), encoding="utf-8")
        return path

    @staticmethod
    def align_to_audio(
        scenes: Sequence[Scene],
        audio_durations: Mapping[int, float],
        *,
        min_seconds: float = MIN_SCENE_SECONDS,
    ) -> list[Scene]:
        """用实际音频时长覆盖分镜时长，保证字幕与旁白对齐。"""
        for scene in scenes:
            duration = audio_durations.get(scene.index)
            if duration is not None and duration > 0:
                scene.duration_seconds = max(min_seconds, float(duration))
        return list(scenes)

    @staticmethod
    def _timestamp(seconds: float) -> str:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        rest = seconds % 60
        return f"{hours:02d}:{minutes:02d}:{rest:06.3f}".replace(".", ",")
