from fastapi import APIRouter, Depends, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..config import settings
from ..database import get_db
from ..models import AgentSession, Message, Project, Task, User
from ..queue import enqueue_task
from ..schemas import MessageCreate, MessageInfo, MessageSent, TaskDetail, TaskInfo
from ..tasks import TaskLimitExceeded, mark_enqueue_failed, save_message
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
        task_id, created = await save_message(db, user, session, data.content)
    except TaskLimitExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    if created:
        try:
            await enqueue_task(redis, task_id)
        except RedisError as exc:
            await mark_enqueue_failed(db, task_id)
            raise HTTPException(status_code=503, detail="任务入队失败") from exc
    return MessageSent(task_id=task_id)


@router.get("/sessions/{session_id}/messages", response_model=list[MessageInfo])
async def list_messages(
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(
            Message.id, Message.task_id, Message.created_at, Message.item,
            Message.full_output.is_not(None).label("output_is_preview"),
        )
        .where(
            Message.session_id == session.id,
            # 用户消息可以没有 type，只排除模型的推理记录。
            Message.item["type"].astext.is_distinct_from("reasoning"),
        )
        .order_by(Message.id)
    )
    return (await db.execute(query)).mappings().all()


@router.get("/sessions/{session_id}/tasks", response_model=list[TaskInfo])
async def list_tasks(
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(
            Task.id, Task.session_id, Task.status, Task.created_at,
            Task.started_at, Task.finished_at, Task.token_usage,
        )
        .where(Task.session_id == session.id)
        .order_by(Task.id.desc())
    )
    return (await db.execute(query)).mappings().all()


@router.get("/tasks/{task_id}", response_model=TaskDetail)
async def get_task(
    task_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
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
