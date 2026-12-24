from collections.abc import AsyncIterator
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..config import settings
from ..database import get_db
from ..events import subscribe
from ..models import AgentSession, Message, Project, Task, User
from ..queue import enqueue_task
from ..schemas import (
    ApprovalDecision, CurrentTask, MessageCreate, MessageInfo, MessageSent, PendingCall, TaskDetail, TaskInfo,
)
from ..tasks import (
    TaskLimitExceeded, get_pending_call, mark_enqueue_failed, request_cancel, restore_pending_approval,
    save_approval, save_message,
)
from .sessions import get_user_session


router = APIRouter(tags=["任务"])


async def check_message_rate(redis: Redis, user_id: int) -> None:
    key = f"message_rate:{user_id}"
    # 第一条消息开始计时，后续消息只增加计数，不延长这一分钟。
    async with redis.pipeline() as pipe:
        pipe.incr(key)
        pipe.expire(key, 60, nx=True)
        count, _ = await pipe.execute()
    if count > settings.messages_per_minute:
        raise HTTPException(status_code=429, detail="发送消息过于频繁，请稍后再试")


@router.post("/sessions/{session_id}/messages")
async def send_message(
    data: MessageCreate,
    request: Request,
    session: AgentSession = Depends(get_user_session),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageSent:
    redis = request.app.state.redis
    try:
        await check_message_rate(redis, user.id)
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="暂时无法发送消息，请稍后再试") from exc

    try:
        task_id, created = await save_message(db, redis, user, session, data.content)
    except TaskLimitExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    if created:
        try:
            await enqueue_task(redis, task_id)
        except RedisError as exc:
            await mark_enqueue_failed(db, redis, task_id)
            raise HTTPException(status_code=503, detail="任务入队失败") from exc
    return MessageSent(task_id=task_id)


def visible_messages():
    return (
        select(
            Message.id, Message.task_id, Message.created_at, Message.item,
            Message.full_output.is_not(None).label("output_is_preview"),
        )
        # 用户消息可以没有 type，只排除模型的推理记录。
        .where(Message.item["type"].astext.is_distinct_from("reasoning"))
        .order_by(Message.id)
    )


@router.get("/sessions/{session_id}/messages", response_model=list[MessageInfo])
async def list_messages(
    role: Literal["user"] | None = None,
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
):
    query = visible_messages().where(Message.session_id == session.id)
    if role:
        query = query.where(Message.item["role"].astext == role)
    return (await db.execute(query)).mappings().all()


@router.get("/sessions/{session_id}/tasks", response_model=list[TaskInfo])
async def list_tasks(
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(
            Task.id, Task.session_id, Task.status, Task.created_at,
            Task.started_at, Task.finished_at, Task.token_usage, Task.result, Task.error,
        )
        .where(Task.session_id == session.id)
        .order_by(Task.id.desc())
    )
    return (await db.execute(query)).mappings().all()


async def get_user_task(
    task_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Task:
    query = (
        select(Task)
        .join(AgentSession)
        .join(Project)
        .where(Task.id == task_id, Project.user_id == user.id)
    )
    task = await db.scalar(query)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.get("/tasks/{task_id}")
async def get_task(
    task: Task = Depends(get_user_task),
    db: AsyncSession = Depends(get_db),
) -> TaskDetail:
    detail = TaskDetail.model_validate(task)
    call = await get_pending_call(db, task)
    if call is not None:
        detail.pending_call = PendingCall.model_validate(call)
    return detail


@router.get("/tasks/{task_id}/messages", response_model=list[MessageInfo])
async def list_task_messages(
    task: Task = Depends(get_user_task),
    db: AsyncSession = Depends(get_db),
):
    query = visible_messages().where(Message.task_id == task.id)
    return (await db.execute(query)).mappings().all()


async def task_subscription(
    request: Request,
    task: Task = Depends(get_user_task),
    db: AsyncSession = Depends(get_db),
) -> AsyncIterator[PubSub]:
    task_id = task.id
    # 归属已确认，事件流不再占用数据库连接。
    await db.close()
    async with request.app.state.redis.pubsub() as pubsub:
        try:
            await subscribe(pubsub, task_id)
        except RedisError as exc:
            raise HTTPException(status_code=503, detail="暂时无法订阅任务进度") from exc
        yield pubsub


@router.get("/tasks/{task_id}/events")
async def task_events(pubsub: PubSub = Depends(task_subscription)) -> StreamingResponse:
    async def stream():
        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15)
            if message is None:
                yield ": keep-alive\n\n"
            else:
                yield f"data: {message['data']}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.post("/tasks/{task_id}/cancel", response_model=CurrentTask)
async def cancel_task(
    request: Request,
    task: Task = Depends(get_user_task),
    db: AsyncSession = Depends(get_db),
):
    await request_cancel(db, request.app.state.redis, task)
    return task


@router.post("/tasks/{task_id}/approval", status_code=202, response_model=CurrentTask)
async def submit_approval(
    data: ApprovalDecision,
    request: Request,
    task: Task = Depends(get_user_task),
    db: AsyncSession = Depends(get_db),
):
    redis = request.app.state.redis
    if not await save_approval(db, redis, task, data.call_id, data.approved):
        raise HTTPException(status_code=409, detail="该调用已不在等待审批，请刷新任务")

    try:
        await enqueue_task(redis, task.id)
    except RedisError as exc:
        await restore_pending_approval(db, redis, task)
        raise HTTPException(status_code=503, detail="任务重新入队失败，请刷新任务后重试") from exc
    return task
