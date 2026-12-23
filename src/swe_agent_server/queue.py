"""通过 Redis Streams 分发任务。"""

from redis.asyncio import Redis
from redis.exceptions import ResponseError


TASK_STREAM = "tasks"
WORKER_GROUP = "workers"


async def enqueue_task(redis: Redis, task_id: int) -> None:
    await redis.xadd(TASK_STREAM, {"task_id": task_id})


async def ensure_consumer_group(redis: Redis) -> None:
    try:
        # 首次启动时也要领取已经在排队的任务。
        await redis.xgroup_create(TASK_STREAM, WORKER_GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if not str(exc).startswith("BUSYGROUP"):
            raise


async def read_task(redis: Redis, consumer: str) -> tuple[str, int]:
    streams = await redis.xreadgroup(
        WORKER_GROUP, consumer, {TASK_STREAM: ">"}, count=1, block=0
    )
    message_id, fields = streams[0][1][0]
    return message_id, int(fields["task_id"])


async def acknowledge_task(redis: Redis, message_id: str) -> None:
    await redis.xack(TASK_STREAM, WORKER_GROUP, message_id)
