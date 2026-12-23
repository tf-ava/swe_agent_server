"""API 和 Worker 共用的任务操作。"""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .models import ACTIVE_STATUSES, AgentSession, Message, Project, Task, TaskStatus, User


class TaskLimitExceeded(Exception):
    """用户已达到任务上限。"""


async def task_usage(db: AsyncSession, user: User) -> tuple[int, int]:
    """返回今天创建的任务数和当前未结束的任务数。"""
    query = (
        select(func.current_date(), func.count(Task.id))
        .join(AgentSession)
        .join(Project)
        .where(Project.user_id == user.id, Task.status.in_(ACTIVE_STATUSES))
    )
    today, active = (await db.execute(query)).one()
    daily = user.daily_task_count if user.quota_date == today else 0
    return daily, active


async def save_message(
    db: AsyncSession, user: User, session: AgentSession, content: str
) -> tuple[int, bool]:
    """保存用户消息，返回任务 ID 和是否需要入队。"""
    # 同一用户可能同时向多个会话发消息，先锁定用户再检查额度。
    await db.refresh(user, with_for_update=True)
    query = (
        select(Task.id)
        .where(Task.session_id == session.id, Task.status.in_(ACTIVE_STATUSES))
        .with_for_update()
    )
    task_id = await db.scalar(query)
    created = task_id is None
    if created:
        daily, active = await task_usage(db, user)
        if daily >= settings.daily_task_limit:
            raise TaskLimitExceeded("已达到今日任务上限")
        if active >= settings.active_task_limit:
            raise TaskLimitExceeded("未结束的任务已达到上限")

        task = Task(session_id=session.id)
        db.add(task)
        await db.flush()
        task_id = task.id
        user.quota_date = func.current_date()
        user.daily_task_count = daily + 1

    item = {"role": "user", "content": content}
    db.add(Message(session_id=session.id, task_id=task_id, item=item))
    session.updated_at = func.now()
    await db.commit()
    return task_id, created


async def mark_enqueue_failed(db: AsyncSession, task_id: int) -> None:
    # Redis 返回错误时，Worker 可能已经领取了任务。
    statement = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        .values(status=TaskStatus.FAILED, error="任务入队失败", finished_at=func.now())
    )
    await db.execute(statement)
    await db.commit()


async def claim_task(db: AsyncSession, task_id: int) -> tuple[Task, str, str | None] | None:
    """领取任务，返回任务、仓库地址和会话首次克隆的提交 ID。"""
    statement = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        .values(status=TaskStatus.RUNNING, started_at=func.coalesce(Task.started_at, func.now()))
        .returning(Task)
    )
    task = await db.scalar(statement)
    if task is None:
        await db.commit()
        return None

    query = (
        select(AgentSession.config, Project.repo_url, AgentSession.base_commit)
        .join(Project)
        .where(AgentSession.id == task.session_id)
    )
    config, repo_url, base_commit = (await db.execute(query)).one()
    # 审批恢复时沿用任务首次执行的配置。
    if task.config is None:
        task.config = config
    await db.commit()
    return task, repo_url, base_commit


async def save_task_result(
    db: AsyncSession, task_id: int, status: TaskStatus,
    message: str | None = None, pending_turn: dict[str, int] | None = None,
) -> None:
    """保存暂停进度或最终结果。每次审批决定只使用一次。"""
    statement = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
        .values(
            status=status,
            result=message if status == TaskStatus.COMPLETED else None,
            error=message if status == TaskStatus.FAILED else None,
            pending_turn=pending_turn,
            approval_decision=None,
            finished_at=None if status == TaskStatus.WAITING_APPROVAL else func.now(),
        )
    )
    await db.execute(statement)
    await db.commit()
