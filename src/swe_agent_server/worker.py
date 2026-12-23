"""运行方式：python -m swe_agent_server.worker"""

import asyncio
import logging
from functools import partial

from redis.asyncio import Redis
from sqlalchemy import select, update

from .agent.config import SessionConfig
from .agent.context import EventCallback
from .agent.orchestrator import TurnResult, resume_turn, run_turn, skip_pending_calls
from .agent.store import AgentStore
from .config import settings
from .database import engine, session_factory
from .events import publish_event
from .models import AgentSession, Task, TaskStatus
from .queue import acknowledge_task, ensure_consumer_group, read_task
from .sandbox import DockerSandbox
from .tasks import claim_task, save_task_result


_running: dict[int, asyncio.Task] = {}


async def watch_cancellations() -> None:
    while True:
        await asyncio.sleep(1)
        if not _running:
            continue
        async with session_factory() as db:
            requested = await db.scalars(
                select(Task.id).where(Task.id.in_(_running.keys()), Task.cancel_requested)
            )
            for task_id in requested:
                job = _running.get(task_id)
                if job is not None and not job.cancelling():
                    job.cancel()


async def _save_patch(sandbox: DockerSandbox, base_commit: str, session_id: int) -> None:
    try:
        patch = await sandbox.generate_patch(base_commit)
        async with session_factory.begin() as db:
            await db.execute(update(AgentSession).where(AgentSession.id == session_id).values(patch=patch))
    except Exception as exc:
        # 补丁导出失败时保留上一次的补丁，不改变任务结果。
        logging.warning("会话 %s 更新补丁失败：%s", session_id, exc)


async def _execute(
    task: Task, repo_url: str, base_commit: str | None, on_event: EventCallback | None, *, steps: int,
) -> tuple[TurnResult, str]:
    config = SessionConfig.model_validate(task.config)
    # 审批决定只在首次恢复时使用，处理补充消息时不能重复执行已批准的调用。
    pending = task.pending_turn if steps == 0 else None
    store = AgentStore(task.session_id, task.id)
    sandbox = DockerSandbox(task.session_id)
    _running[task.id] = asyncio.current_task()
    try:
        await sandbox.start()
        if base_commit is None:
            base_commit = await sandbox.clone_repository(repo_url)
            async with session_factory.begin() as db:
                await db.execute(
                    update(AgentSession).where(AgentSession.id == task.session_id).values(base_commit=base_commit)
                )

        instructions = None
        if config.load_project_instructions:
            instructions = await sandbox.read_project_instructions()
    except (Exception, asyncio.CancelledError):
        del _running[task.id]
        if pending is not None:
            await skip_pending_calls(store, pending["pending_call_item_id"], "准备执行环境时中断")
        raise
    else:
        result = None
        try:
            if pending is not None:
                result = await resume_turn(
                    store, config, sandbox, pending, approved=task.approval_decision,
                    project_instructions=instructions, on_event=on_event,
                )
            else:
                result = await run_turn(
                    store, config, sandbox, steps=steps, project_instructions=instructions, on_event=on_event,
                )
            return result, base_commit
        finally:
            # 进入清理阶段后，轮询协程不再中断补丁保存和容器删除。
            del _running[task.id]
            if result is None or result.status != TaskStatus.WAITING_APPROVAL:
                await _save_patch(sandbox, base_commit, task.session_id)
    finally:
        try:
            await sandbox.close()
        except (OSError, RuntimeError) as exc:
            logging.warning("任务 %s 清理容器失败：%s", task.id, exc)


async def run_task(task_id: int, redis: Redis) -> None:
    async with session_factory() as db:
        work = await claim_task(db, redis, task_id)
        if work is None:
            return

        task, repo_url, base_commit = work
        on_event = partial(publish_event, redis, task_id)
        steps = 0
        while True:
            try:
                job = asyncio.create_task(_execute(task, repo_url, base_commit, on_event, steps=steps))
                result, base_commit = await job
            except asyncio.CancelledError:
                await save_task_result(db, redis, task_id, TaskStatus.CANCELLED)
                # 用户只取消当前任务。Worker 退出时，消费协程本身也会收到取消请求。
                if asyncio.current_task().cancelling():
                    raise
                return
            except Exception as exc:
                result = TurnResult(TaskStatus.FAILED, str(exc) or type(exc).__name__)

            saved = await save_task_result(
                db, redis, task_id, result.status, result.message, result.pending_turn,
                last_item_id=result.last_item_id,
            )
            if saved:
                return
            steps = result.steps


async def consume(redis: Redis, consumer: str) -> None:
    while True:
        message_id, task_id = await read_task(redis, consumer)
        await run_task(task_id, redis)
        await acknowledge_task(redis, message_id)


async def main() -> None:
    try:
        async with Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=None) as redis:
            await ensure_consumer_group(redis)
            async with asyncio.TaskGroup() as group:
                group.create_task(watch_cancellations())
                for i in range(settings.worker_concurrency):
                    group.create_task(consume(redis, f"worker-{i}"))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
