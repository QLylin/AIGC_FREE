"""提示词模板：加载与渲染。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

DEFAULT_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "prompts"
STORYBOARD_TEMPLATE = "storyboard.txt"


class PromptService:
    """把模板中的 `{{token}}` 替换为实际值，避免 str.format 与 JSON 花括号冲突。"""

    def __init__(self, template_dir: str | Path | None = None) -> None:
        self.template_dir = Path(template_dir) if template_dir else DEFAULT_TEMPLATE_DIR
        self._cache: dict[str, str] = {}

    def load(self, name: str) -> str:
        if name not in self._cache:
            path = self.template_dir / name
            if not path.is_file():
                raise FileNotFoundError(f"提示词模板不存在: {path}")
            self._cache[name] = path.read_text(encoding="utf-8")
        return self._cache[name]

    def render_storyboard(
        self,
        *,
        topic: str,
        style: str,
        scene_count: int,
        seconds_per_scene: float,
    ) -> str:
        template = self.load(STORYBOARD_TEMPLATE)
        replacements = {
            "{{topic}}": topic,
            "{{style}}": style,
            "{{scene_count}}": str(scene_count),
            "{{seconds_per_scene}}": f"{seconds_per_scene:g}",
        }
        rendered = template
        for token, value in replacements.items():
            rendered = rendered.replace(token, value)
        return rendered

    @staticmethod
    def storyboard_schema() -> dict[str, Any]:
        """分镜 JSON 的结构约束，供厂商结构化输出或本地校验使用。"""
        return {
            "type": "object",
            "required": ["scenes"],
            "properties": {
                "scenes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["narration", "image_prompt", "motion_prompt"],
                        "properties": {
                            "narration": {"type": "string"},
                            "image_prompt": {"type": "string"},
                            "motion_prompt": {"type": "string"},
                            "duration_seconds": {"type": "number"},
                        },
                    },
                }
            },
        }
