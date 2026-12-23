"""运行方式：python -m swe_agent_server.worker"""

import asyncio

from redis.asyncio import Redis

from .config import settings
from .database import engine, session_factory
from .queue import acknowledge_task, ensure_consumer_group, read_task
from .tasks import claim_task, finish_task


async def run_mock_task(task_id: int) -> str:
    """接入 Agent 前，模拟一次耗时任务。"""
    await asyncio.sleep(3)
    return f"模拟任务 {task_id} 已完成"


async def consume(redis: Redis, consumer: str) -> None:
    while True:
        message_id, task_id = await read_task(redis, consumer)
        async with session_factory() as db:
            if await claim_task(db, task_id):
                try:
                    result = await run_mock_task(task_id)
                except Exception as exc:
                    await finish_task(db, task_id, error=str(exc) or type(exc).__name__)
                else:
                    await finish_task(db, task_id, result=result)

        # 任务结果已提交，或这条消息对应的任务已无需执行。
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
