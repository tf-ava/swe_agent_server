"""运行方式：python -m swe_agent_server.worker"""

import asyncio
import logging

from redis.asyncio import Redis
from sqlalchemy import update

from .agent.config import SessionConfig
from .agent.context import EventCallback
from .agent.orchestrator import TurnResult, resume_turn, run_turn, skip_pending_calls
from .agent.store import AgentStore
from .config import settings
from .database import engine, session_factory
from .models import AgentSession, Task, TaskStatus
from .queue import acknowledge_task, ensure_consumer_group, read_task
from .sandbox import DockerSandbox
from .tasks import claim_task, save_task_result


async def _save_patch(sandbox: DockerSandbox, base_commit: str, session_id: int) -> None:
    try:
        patch = await sandbox.generate_patch(base_commit)
        async with session_factory.begin() as db:
            await db.execute(update(AgentSession).where(AgentSession.id == session_id).values(patch=patch))
    except Exception as exc:
        # 补丁导出失败时保留上一次的补丁，不改变任务结果。
        logging.warning("会话 %s 更新补丁失败：%s", session_id, exc)


async def _execute(
    task: Task, repo_url: str, base_commit: str | None, on_event: EventCallback | None,
) -> TurnResult:
    config = SessionConfig.model_validate(task.config)
    store = AgentStore(task.session_id, task.id)
    sandbox = DockerSandbox(task.session_id)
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
        if task.pending_turn is not None:
            await skip_pending_calls(store, task.pending_turn["pending_call_item_id"], "准备执行环境时中断")
        raise
    else:
        result = None
        try:
            if task.pending_turn is not None:
                result = await resume_turn(
                    store, config, sandbox, task.pending_turn, approved=task.approval_decision,
                    project_instructions=instructions, on_event=on_event,
                )
            else:
                result = await run_turn(
                    store, config, sandbox, project_instructions=instructions, on_event=on_event,
                )
            return result
        finally:
            # 执行失败或取消时也可能已经改过文件。
            if result is None or result.status != TaskStatus.WAITING_APPROVAL:
                await _save_patch(sandbox, base_commit, task.session_id)
    finally:
        try:
            await sandbox.close()
        except (OSError, RuntimeError) as exc:
            logging.warning("任务 %s 清理容器失败：%s", task.id, exc)


async def run_task(task_id: int, *, on_event: EventCallback | None = None) -> None:
    async with session_factory() as db:
        work = await claim_task(db, task_id)
        if work is None:
            return

        task, repo_url, base_commit = work
        try:
            result = await _execute(task, repo_url, base_commit, on_event)
        except asyncio.CancelledError:
            await save_task_result(db, task_id, TaskStatus.CANCELLED)
            raise
        except Exception as exc:
            result = TurnResult(TaskStatus.FAILED, str(exc) or type(exc).__name__)

        await save_task_result(db, task_id, result.status, result.message, result.pending_turn)


async def consume(redis: Redis, consumer: str) -> None:
    while True:
        message_id, task_id = await read_task(redis, consumer)
        await run_task(task_id)
        await acknowledge_task(redis, message_id)


async def main() -> None:
    try:
        async with Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=None) as redis:
            await ensure_consumer_group(redis)
            async with asyncio.TaskGroup() as group:
                for i in range(settings.worker_concurrency):
                    group.create_task(consume(redis, f"worker-{i}"))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
