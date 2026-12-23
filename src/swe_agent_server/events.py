"""按任务发布和订阅实时进度。历史和任务状态仍从数据库读取。"""

import asyncio
import json
import logging
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError


def _channel(task_id: int) -> str:
    return f"task:{task_id}:events"


async def publish_event(redis: Redis, task_id: int, event: dict[str, Any]) -> None:
    data = json.dumps({**event, "task_id": task_id}, ensure_ascii=False)
    try:
        # Worker 等待队列消息时没有超时限制，发布进度时不能一直阻塞任务。
        async with asyncio.timeout(2):
            await redis.publish(_channel(task_id), data)
    except (RedisError, TimeoutError) as exc:
        logging.warning("任务 %s 发布进度失败：%s", task_id, exc)


async def subscribe(pubsub: PubSub, task_id: int) -> None:
    await pubsub.subscribe(_channel(task_id))
    # 等 Redis 确认订阅后再返回 HTTP 响应，客户端此时可以查询任务详情。
    await pubsub.get_message(timeout=None)
