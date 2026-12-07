"""领域事件：描述项目生命周期中的关键事实，供日志与后续分析使用。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.domain.models import VideoProject


class EventType(StrEnum):
    PROJECT_CREATED = "project.created"
    PROJECT_CANCELLED = "project.cancelled"
    PROJECT_COMPLETED = "project.completed"
    PROJECT_FAILED = "project.failed"


@dataclass(frozen=True)
class DomainEvent:
    type: EventType
    project_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["type"] = self.type.value
        return data


def _base_payload(project: VideoProject) -> dict[str, Any]:
    return {
        "topic": project.topic,
        "style": project.style,
        "scene_count": project.scene_count,
        "status": project.status.value,
    }


def project_created(project: VideoProject) -> DomainEvent:
    return DomainEvent(EventType.PROJECT_CREATED, project.id, _base_payload(project))


def project_cancelled(project: VideoProject) -> DomainEvent:
    return DomainEvent(EventType.PROJECT_CANCELLED, project.id, _base_payload(project))


def project_completed(project: VideoProject) -> DomainEvent:
    payload = _base_payload(project)
    payload["output_url"] = project.output_url
    return DomainEvent(EventType.PROJECT_COMPLETED, project.id, payload)


def project_failed(project: VideoProject) -> DomainEvent:
    payload = _base_payload(project)
    payload["error"] = project.error
    return DomainEvent(EventType.PROJECT_FAILED, project.id, payload)
