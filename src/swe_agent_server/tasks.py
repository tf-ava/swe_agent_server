"""API 和 Worker 共用的任务操作。"""

from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .agent.store import AgentStore
from .agent.tools.execution import format_tool_output
from .config import settings
from .events import publish_event
from .models import ACTIVE_STATUSES, AgentSession, Message, Project, Task, TaskStatus, User


class TaskLimitExceeded(Exception):
    """用户已达到任务上限。"""


async def _notify_status(redis: Redis, task_id: int, status: TaskStatus) -> None:
    await publish_event(redis, task_id, {"type": "task_status_changed", "status": status})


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
    db: AsyncSession, redis: Redis, user: User, session: AgentSession, content: str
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
    if created:
        await _notify_status(redis, task_id, TaskStatus.PENDING)
    return task_id, created


async def mark_enqueue_failed(db: AsyncSession, redis: Redis, task_id: int) -> None:
    # Redis 返回错误时，Worker 可能已经领取了任务。
    statement = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        .values(status=TaskStatus.FAILED, error="任务入队失败", finished_at=func.now())
    )
    changed = await db.scalar(statement.returning(Task.id))
    await db.commit()
    if changed is not None:
        await _notify_status(redis, task_id, TaskStatus.FAILED)


async def get_pending_call(db: AsyncSession, task: Task) -> dict[str, Any] | None:
    if task.status != TaskStatus.WAITING_APPROVAL:
        return None
    return await db.scalar(
        select(Message.item).where(
            Message.task_id == task.id, Message.id == task.pending_turn["pending_call_item_id"]
        )
    )


async def save_approval(db: AsyncSession, redis: Redis, task: Task, call_id: str, approved: bool) -> bool:
    """锁定任务后核对当前调用，同一次审批只接受一个决定。"""
    await db.refresh(task, with_for_update=True)
    call = await get_pending_call(db, task)
    if call is None or call["call_id"] != call_id:
        return False

    task.approval_decision = approved
    task.status = TaskStatus.PENDING
    await db.commit()
    await _notify_status(redis, task.id, TaskStatus.PENDING)
    return True


async def restore_pending_approval(db: AsyncSession, redis: Redis, task: Task) -> None:
    """重新入队失败时，只恢复仍在排队的这次审批。"""
    changed = await db.scalar(
        update(Task)
        .where(Task.id == task.id, Task.status == TaskStatus.PENDING, Task.pending_turn == task.pending_turn)
        .values(status=TaskStatus.WAITING_APPROVAL, approval_decision=None)
        .returning(Task.id)
    )
    await db.commit()
    if changed is not None:
        await _notify_status(redis, task.id, TaskStatus.WAITING_APPROVAL)


async def _finish_cancel(db: AsyncSession, redis: Redis, task: Task, pending_turn: dict[str, int] | None) -> None:
    # 审批后重新排队的任务也可能还有未执行的调用。
    if pending_turn is not None:
        store = AgentStore(task.session_id, task.id)
        calls = await store.remaining_calls(db, pending_turn["pending_call_item_id"])
        for call in calls:
            output = format_tool_output(call.item["call_id"], {"success": False, "error": "任务已取消，已跳过调用"})
            db.add(Message(session_id=task.session_id, task_id=task.id, item=output))
        await db.execute(update(AgentSession).where(AgentSession.id == task.session_id).values(updated_at=func.now()))

    task.status = TaskStatus.CANCELLED
    task.finished_at = func.now()
    task.pending_turn = None
    task.approval_decision = None
    task.cancel_requested = False
    await db.commit()
    await _notify_status(redis, task.id, TaskStatus.CANCELLED)


async def request_cancel(db: AsyncSession, redis: Redis, task: Task) -> None:
    await db.refresh(task, with_for_update=True)
    if task.status == TaskStatus.RUNNING:
        task.cancel_requested = True
        await db.commit()
    elif task.status in (TaskStatus.PENDING, TaskStatus.WAITING_APPROVAL):
        await _finish_cancel(db, redis, task, task.pending_turn)


async def claim_task(db: AsyncSession, redis: Redis, task_id: int) -> tuple[Task, str, str | None] | None:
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
    await _notify_status(redis, task_id, TaskStatus.RUNNING)
    return task, repo_url, base_commit


async def save_task_result(
    db: AsyncSession, redis: Redis, task_id: int, status: TaskStatus,
    message: str | None = None, pending_turn: dict[str, int] | None = None, *, last_item_id: int = 0,
) -> bool:
    """有模型尚未看到的用户补充时返回 False，Worker 继续执行当前任务。"""
    # 与追加消息、取消请求锁定同一条任务，避免两次轮询之间收到的取消被覆盖。
    task = await db.get(Task, task_id, with_for_update=True, populate_existing=True)
    if task is None or task.status != TaskStatus.RUNNING:
        return True
    if task.cancel_requested or status == TaskStatus.CANCELLED:
        await _finish_cancel(db, redis, task, pending_turn)
        return True

    if status == TaskStatus.COMPLETED:
        new_message = select(Message.id).where(
            Message.task_id == task_id,
            Message.id > last_item_id,
            Message.item["role"].astext == "user",
        )
        if await db.scalar(new_message.exists().select()):
            await db.commit()
            return False

    task.status = status
    task.result = message if status == TaskStatus.COMPLETED else None
    task.error = message if status == TaskStatus.FAILED else None
    task.pending_turn = pending_turn
    task.approval_decision = None
    task.finished_at = None if status == TaskStatus.WAITING_APPROVAL else func.now()
    await db.commit()
    await _notify_status(redis, task_id, status)
    return True
