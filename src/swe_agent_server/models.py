"""平台的五张业务表。"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    # 删除会话会一并删除任务，因此每日用量单独保存在用户记录中。
    quota_date: Mapped[date] = mapped_column(server_default=func.current_date())
    daily_task_count: Mapped[int] = mapped_column(server_default="0")


class Project(Base):
    __tablename__ = "projects"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    repo_url: Mapped[str] = mapped_column(Text)


class AgentSession(Base):
    __tablename__ = "sessions"

    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    base_commit: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    summary_start_id: Mapped[int | None] = mapped_column(BigInteger)
    summary_end_id: Mapped[int | None] = mapped_column(BigInteger)
    patch: Mapped[bytes | None]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


ACTIVE_STATUSES = (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.WAITING_APPROVAL)


class Task(Base):
    __tablename__ = "tasks"

    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text, server_default=TaskStatus.PENDING)
    # 首次执行时保存本轮配置，审批后继续使用。
    config: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    pending_turn: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    approval_decision: Mapped[bool | None]
    cancel_requested: Mapped[bool] = mapped_column(server_default="false")
    token_usage: Mapped[int] = mapped_column(BigInteger, server_default="0")
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(status.in_(list(TaskStatus)), name="ck_task_status"),
        Index("ix_tasks_session_created", "session_id", "created_at"),
        Index(
            "uq_active_task_per_session", "session_id",
            unique=True, postgresql_where=status.in_(ACTIVE_STATUSES),
        ),
        # 供消息表的联合外键引用，防止把消息写入其他会话。
        UniqueConstraint("id", "session_id"),
    )


class Message(Base):
    __tablename__ = "messages"

    session_id: Mapped[int] = mapped_column(BigInteger)
    task_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # 同一次模型回复中的多条记录共用一个 response_id。
    response_id: Mapped[UUID | None]
    item: Mapped[dict[str, Any]] = mapped_column(JSONB)
    full_output: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        ForeignKeyConstraint(
            ["task_id", "session_id"], ["tasks.id", "tasks.session_id"], ondelete="CASCADE"
        ),
        Index("ix_messages_session_id_id", "session_id", "id"),
    )
