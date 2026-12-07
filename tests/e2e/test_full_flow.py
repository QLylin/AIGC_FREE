"""端到端：创建任务 → 查询状态 → 订阅进度 → 拿到成片 URL。

使用桩 Provider 与合成替身，不依赖真实厂商与 ffmpeg。
"""

from __future__ import annotations

import json
from pathlib import Path

from httpx import AsyncClient

from app.config import Settings


async def test_full_flow(client: AsyncClient, settings: Settings) -> None:
    created = await client.post(
        "/api/v1/videos",
        json={
            "topic": "一只猫在赛博城市里漫步",
            "style": "cinematic",
            "scene_count": 2,
            "aspect_ratio": "16:9",
            "voice": "zh-CN-XiaoxiaoNeural",
        },
    )
    assert created.status_code == 202
    project_id = created.json()["id"]

    detail = (await client.get(f"/api/v1/videos/{project_id}")).json()
    assert detail["status"] == "completed"
    assert detail["output_url"] == f"/media/{project_id}.mp4"
    assert len(detail["scenes"]) == 2
    for scene in detail["scenes"]:
        assert scene["image_url"].startswith("/media/")
        assert scene["video_url"].startswith("/media/")
        assert scene["audio_url"].startswith("/media/")

    output_file = Path(settings.LOCAL_STORAGE_DIR) / f"{project_id}.mp4"
    assert output_file.exists()
    subtitle_file = Path(settings.LOCAL_STORAGE_DIR) / f"{project_id}.srt"
    assert subtitle_file.exists()

    events: list[dict[str, object]] = []
    async with client.stream("GET", f"/api/v1/videos/{project_id}/events") as stream:
        assert stream.status_code == 200
        async for line in stream.aiter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
    assert events
    assert events[-1]["status"] == "completed"

    listing = (await client.get("/api/v1/videos", params={"limit": 10})).json()
    assert listing["total"] >= 1
    assert any(item["id"] == project_id for item in listing["items"])
