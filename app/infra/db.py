"""元数据持久化：SQLAlchemy async engine、ORM 模型与仓储层。

队列里只传 project_id，项目本体在 worker 中按 id 重新加载，避免大对象在消息中间件里流转。
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload

from app.config import Settings
from app.domain.models import Scene, TaskStatus, VideoProject


class Base(DeclarativeBase):
    pass


class VideoProjectModel(Base):
    __tablename__ = "video_projects"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    style: Mapped[str] = mapped_column(String(64), nullable=False, default="cinematic")
    aspect_ratio: Mapped[str] = mapped_column(String(16), nullable=False, default="16:9")
    # 与 domain 默认值保持一致（实际插入时总由 _to_model 显式赋值，这里只是别让人误读）
    scene_count: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=TaskStatus.PENDING.value)
    output_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    # 任务归属：为 None 表示历史数据或未启用鉴权
    owner_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    scenes: Mapped[list[SceneModel]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="SceneModel.scene_index",
    )


class SceneModel(Base):
    __tablename__ = "scenes"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("video_projects.id", ondelete="CASCADE"),
        primary_key=True,
    )
    scene_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    narration: Mapped[str] = mapped_column(Text, nullable=False, default="")
    image_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    motion_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=5.0)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    audio_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    project: Mapped[VideoProjectModel] = relationship(back_populates="scenes")


class ProjectRepository(Protocol):
    async def create(self, project: VideoProject) -> VideoProject: ...

    async def get(self, project_id: str) -> VideoProject | None: ...

    async def list(
        self, *, limit: int, offset: int, owner_id: str | None = None
    ) -> tuple[list[VideoProject], int]: ...

    async def save(self, project: VideoProject) -> VideoProject: ...

    async def is_cancelled(self, project_id: str) -> bool: ...


class InMemoryVideoProjectRepository:
    """单进程内存仓储：本地开发与测试使用，不跨进程共享。"""

    def __init__(self) -> None:
        self._projects: dict[str, VideoProject] = {}

    async def create(self, project: VideoProject) -> VideoProject:
        self._projects[project.id] = project
        return project

    async def get(self, project_id: str) -> VideoProject | None:
        return self._projects.get(project_id)

    async def list(
        self, *, limit: int, offset: int, owner_id: str | None = None
    ) -> tuple[list[VideoProject], int]:
        items = list(self._projects.values())
        if owner_id is not None:
            items = [item for item in items if item.owner_id == owner_id]
        ordered = sorted(items, key=lambda item: item.created_at, reverse=True)
        return ordered[offset : offset + limit], len(ordered)

    async def save(self, project: VideoProject) -> VideoProject:
        self._projects[project.id] = project
        return project

    async def is_cancelled(self, project_id: str) -> bool:
        project = self._projects.get(project_id)
        return project is not None and project.status == TaskStatus.CANCELLED


class DbVideoProjectRepository:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """暴露给就绪探针：复用同一个连接池，别为探活再建一个 engine。"""
        return self._factory

    async def create(self, project: VideoProject) -> VideoProject:
        async with session_scope(self._factory) as session:
            session.add(_to_model(project))
        return project

    async def get(self, project_id: str) -> VideoProject | None:
        async with self._factory() as session:
            model = await session.get(
                VideoProjectModel,
                project_id,
                options=[selectinload(VideoProjectModel.scenes)],
            )
        return _to_domain(model) if model is not None else None

    async def list(
        self, *, limit: int, offset: int, owner_id: str | None = None
    ) -> tuple[list[VideoProject], int]:
        async with self._factory() as session:
            count_stmt = select(func.count()).select_from(VideoProjectModel)
            list_stmt = (
                select(VideoProjectModel)
                .options(selectinload(VideoProjectModel.scenes))
                .order_by(VideoProjectModel.created_at.desc())
            )
            if owner_id is not None:
                count_stmt = count_stmt.where(VideoProjectModel.owner_id == owner_id)
                list_stmt = list_stmt.where(VideoProjectModel.owner_id == owner_id)

            total = await session.scalar(count_stmt)
            result = await session.execute(list_stmt.limit(limit).offset(offset))
            models = result.scalars().all()
        return [_to_domain(model) for model in models], int(total or 0)

    async def save(self, project: VideoProject) -> VideoProject:
        async with session_scope(self._factory) as session:
            model = await session.get(
                VideoProjectModel,
                project.id,
                options=[selectinload(VideoProjectModel.scenes)],
            )
            if model is None:
                session.add(_to_model(project))
            else:
                _apply(model, project)
        return project

    async def is_cancelled(self, project_id: str) -> bool:
        async with self._factory() as session:
            status = await session.scalar(
                select(VideoProjectModel.status).where(VideoProjectModel.id == project_id)
            )
        return status == TaskStatus.CANCELLED.value


def build_engine_kwargs(database_url: str, settings: Settings) -> dict[str, Any]:
    """引擎兜底参数：连接/语句超时、连接池健康检查。

    没有 connect 超时，一次 DNS 或网络挂起就能把整个 worker 卡住；
    没有 command 超时，一个等锁的语句会让任务无声地卡到 Celery 硬超时。
    """
    kwargs: dict[str, Any] = {
        "echo": False,
        "pool_pre_ping": settings.DB_POOL_PRE_PING,
        "pool_recycle": settings.DB_POOL_RECYCLE,
    }
    if database_url.startswith("postgresql"):
        kwargs.update(
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            connect_args={
                "timeout": settings.DB_CONNECT_TIMEOUT,
                "command_timeout": settings.DB_COMMAND_TIMEOUT,
            },
        )
    elif database_url.startswith("sqlite"):
        # SQLite 的连接参数与池语义不同，只保留 pre_ping，避免传入不支持的参数
        kwargs.pop("pool_recycle", None)
    return kwargs


def make_session_factory(
    database_url: str, settings: Settings | None = None
) -> async_sessionmaker[AsyncSession]:
    kwargs = build_engine_kwargs(database_url, settings or Settings())
    engine = create_async_engine(database_url, **kwargs)
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


_repository_cache: dict[str, ProjectRepository] = {}
_repository_lock = threading.Lock()


def build_repository(settings: Settings) -> ProjectRepository:
    """仓储是长生命周期资源，db 模式必须复用。

    `create_async_engine` 自带连接池，而 celery 模式下 `execute()` **每个任务**
    都会调到这里。按任务重建就等于一个 worker 跑 100 个任务留下 100 个连接池，
    PostgreSQL 的 max_connections 很快被打满，最后所有任务一起卡在等连接上，
    表现为「任务莫名超时」而不是明显的连接错误。

    memory 模式不缓存：它只是一个 dict，且必须跟着调用方走——缓存反而会让
    不同测试、不同线程看到彼此的数据。
    """
    if settings.REPOSITORY != "db":
        return InMemoryVideoProjectRepository()

    with _repository_lock:
        repository = _repository_cache.get(settings.DATABASE_URL)
        if repository is None:
            repository = DbVideoProjectRepository(
                make_session_factory(settings.DATABASE_URL, settings)
            )
            _repository_cache[settings.DATABASE_URL] = repository
        return repository


def reset_repository_cache() -> None:
    """测试用：清掉缓存的 engine，避免用例之间共享连接池。"""
    with _repository_lock:
        _repository_cache.clear()


async def ping_database(settings: Settings) -> None:
    """就绪探针用：执行 `SELECT 1`。

    复用缓存的 engine —— 探针每次新建 engine 就等于每次新增一个连接池，
    探活本身反而会把连接数打满。
    """
    factory = getattr(build_repository(settings), "session_factory", None)
    if factory is None:
        return  # 内存仓储没有数据库可探
    async with factory() as session:
        await session.execute(text("SELECT 1"))


def _scene_to_model(project_id: str, scene: Scene) -> SceneModel:
    return SceneModel(
        project_id=project_id,
        scene_index=scene.index,
        narration=scene.narration,
        image_prompt=scene.image_prompt,
        motion_prompt=scene.motion_prompt,
        duration_seconds=scene.duration_seconds,
        image_url=scene.image_url,
        video_url=scene.video_url,
        audio_url=scene.audio_url,
    )


def _to_model(project: VideoProject) -> VideoProjectModel:
    return VideoProjectModel(
        id=project.id,
        topic=project.topic,
        style=project.style,
        aspect_ratio=project.aspect_ratio,
        scene_count=project.scene_count,
        status=project.status.value,
        output_url=project.output_url,
        error=project.error,
        meta=dict(project.meta),
        owner_id=project.owner_id,
        created_at=project.created_at,
        updated_at=project.updated_at,
        scenes=[_scene_to_model(project.id, scene) for scene in project.scenes],
    )


def _apply(model: VideoProjectModel, project: VideoProject) -> None:
    model.topic = project.topic
    model.style = project.style
    model.aspect_ratio = project.aspect_ratio
    model.scene_count = project.scene_count
    model.status = project.status.value
    model.output_url = project.output_url
    model.error = project.error
    model.meta = dict(project.meta)
    model.owner_id = project.owner_id
    model.created_at = project.created_at
    model.updated_at = project.updated_at
    model.scenes.clear()
    for scene in project.scenes:
        model.scenes.append(_scene_to_model(project.id, scene))


def _to_domain(model: VideoProjectModel) -> VideoProject:
    scenes: Sequence[SceneModel] = sorted(model.scenes, key=lambda item: item.scene_index)
    return VideoProject(
        id=model.id,
        topic=model.topic,
        style=model.style,
        aspect_ratio=model.aspect_ratio,
        scene_count=model.scene_count,
        status=TaskStatus(model.status),
        scenes=[
            Scene(
                index=item.scene_index,
                narration=item.narration,
                image_prompt=item.image_prompt,
                motion_prompt=item.motion_prompt,
                duration_seconds=item.duration_seconds,
                image_url=item.image_url,
                video_url=item.video_url,
                audio_url=item.audio_url,
            )
            for item in scenes
        ],
        output_url=model.output_url,
        error=model.error,
        created_at=_as_utc(model.created_at),
        updated_at=_as_utc(model.updated_at),
        meta=dict(model.meta or {}),
        owner_id=model.owner_id,
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value
