"""脚本与提示词服务单测。"""

from __future__ import annotations

from app.services.prompt import PromptService
from app.services.script import ScriptService
from tests.conftest import FakeLLMProvider


def test_render_storyboard_replaces_all_tokens() -> None:
    prompt = PromptService().render_storyboard(
        topic="一只猫在赛博城市里漫步",
        style="cinematic",
        scene_count=4,
        seconds_per_scene=5.0,
    )

    assert "一只猫在赛博城市里漫步" in prompt
    assert "cinematic" in prompt
    assert "{{" not in prompt
    assert "4 个连续分镜" in prompt


def test_storyboard_schema_requires_scenes() -> None:
    schema = PromptService.storyboard_schema()

    assert schema["required"] == ["scenes"]
    assert schema["properties"]["scenes"]["type"] == "array"


def test_missing_template_raises() -> None:
    try:
        PromptService().load("not-exists.txt")
    except FileNotFoundError as exc:
        assert "not-exists.txt" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应当抛出 FileNotFoundError")


async def test_script_service_fills_missing_fields() -> None:
    service = ScriptService(FakeLLMProvider([{"narration": "只有旁白"}]))

    scenes = await service.build_storyboard("赛博城市", style="cinematic", scene_count=1)

    assert len(scenes) == 1
    scene = scenes[0]
    assert scene.index == 1
    assert scene.narration == "只有旁白"
    assert scene.image_prompt == "赛博城市"
    assert scene.motion_prompt
    assert scene.duration_seconds == 5.0


async def test_script_service_truncates_extra_scenes() -> None:
    provider = FakeLLMProvider(
        [{"narration": f"第 {index} 幕"} for index in range(1, 6)],
    )
    service = ScriptService(provider)

    scenes = await service.build_storyboard("主题", style="anime", scene_count=3)

    assert [scene.index for scene in scenes] == [1, 2, 3]
    assert provider.calls == 1


async def test_script_service_accepts_plain_strings() -> None:
    service = ScriptService(FakeLLMProvider(["纯文本分镜"]))  # type: ignore[arg-type]

    scenes = await service.build_storyboard("主题", style="cinematic", scene_count=1)

    assert scenes[0].narration == "纯文本分镜"
