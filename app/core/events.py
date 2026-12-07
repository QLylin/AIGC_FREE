"""统一进度事件：Worker 发布，API 层通过 SSE 推给前端。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass
class ProgressEvent:
    project_id: str
    status: str
    stage: str
    progress: float  # 0.0 ~ 1.0
    message: str = ""
    payload: dict[str, Any] | None = None
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
