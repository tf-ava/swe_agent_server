"""Agent 读写会话历史、摘要和本轮任务的 Token 用量。"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import session_factory
from ..models import AgentSession, Message, Task


TOOL_PREVIEW_CHARS = 2048


@dataclass(slots=True)
class StoredItem:
    """上下文可以缩短工具结果，数据库中的原文保持不变。"""

    item_id: int
    response_id: UUID | None
    item: dict[str, Any]
    output_is_preview: bool = False

    @classmethod
    def from_message(cls, message: Message) -> "StoredItem":
        item = message.item
        if message.full_output is not None:
            item = {**item, "output": message.full_output}
        return cls(message.id, message.response_id, item)


@dataclass(frozen=True, slots=True)
class AgentStore:
    """每个任务使用一个实例。读取整个会话的历史，新增记录归入当前任务。"""

    session_id: int
    task_id: int

    async def get_turn_start_id(self) -> int:
        """首条用户消息已由 API 写入，后续补充不改变本轮起点。"""
        query = (
            select(Message.id)
            .where(
                Message.session_id == self.session_id,
                Message.task_id == self.task_id,
                Message.item["role"].astext == "user",
            )
            .order_by(Message.id)
            .limit(1)
        )
        async with session_factory() as db:
            return (await db.execute(query)).scalar_one()

    async def load_items(self, *, after_id: int = 0) -> list[StoredItem]:
        query = (
            select(Message)
            .where(Message.session_id == self.session_id, Message.id > after_id)
            .order_by(Message.id)
        )
        async with session_factory() as db:
            return [StoredItem.from_message(row) for row in await db.scalars(query)]

    async def append_response(self, items: list[dict[str, Any]]) -> list[int]:
        """一次写入同一回复的全部输出，返回与原顺序对应的记录 ID。"""
        for item in items:
            kind = item.get("type")
            if kind == "message":
                if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
                    raise ValueError("模型消息格式不正确")
            elif kind == "function_call":
                if not item.get("call_id") or not item.get("name") or not isinstance(item.get("arguments"), str):
                    raise ValueError("工具调用缺少调用 ID、名称或参数")
            elif kind != "reasoning":
                raise ValueError(f"不支持的模型输出类型：{kind}")

        response_id = uuid4()
        messages = [
            Message(session_id=self.session_id, task_id=self.task_id, response_id=response_id, item=item)
            for item in items
        ]
        await self._write_items(messages)
        return [message.id for message in messages]

    async def append_item(self, item: dict[str, Any]) -> int:
        """保存工具结果。长输出在对话列表中只显示开头。"""
        if item.get("type") != "function_call_output" or not item.get("call_id"):
            raise ValueError("工具结果必须包含对应的调用 ID")
        full_output = None
        if len(item["output"]) > TOOL_PREVIEW_CHARS:
            full_output = item["output"]
            item = {**item, "output": full_output[:TOOL_PREVIEW_CHARS]}
        message = Message(
            session_id=self.session_id, task_id=self.task_id, item=item, full_output=full_output
        )
        await self._write_items([message])
        return message.id

    async def _write_items(self, messages: list[Message]) -> None:
        async with session_factory.begin() as db:
            # 与 API 追加消息时锁定同一条任务，保证同一任务的消息按 ID 顺序提交。
            await db.execute(select(Task.id).where(Task.id == self.task_id).with_for_update())
            db.add_all(messages)
            await db.execute(
                update(AgentSession).where(AgentSession.id == self.session_id).values(updated_at=func.now())
            )

    async def load_remaining_calls(self, item_id: int) -> list[StoredItem]:
        async with session_factory() as db:
            return await self.remaining_calls(db, item_id)

    async def remaining_calls(self, db: AsyncSession, item_id: int) -> list[StoredItem]:
        """在当前事务中，从待批调用开始读取同一次回复中的工具调用。"""
        calls = select(Message).where(
            Message.session_id == self.session_id,
            Message.task_id == self.task_id,
            Message.item["type"].astext == "function_call",
        )
        first = await db.scalar(calls.where(Message.id == item_id))
        if first is None or first.response_id is None:
            raise ValueError("当前任务中找不到指定的工具调用")
        query = calls.where(
            Message.response_id == first.response_id, Message.id > item_id
        ).order_by(Message.id)
        remaining = await db.scalars(query)
        return [StoredItem.from_message(row) for row in [first, *remaining]]

    async def load_summary(self) -> tuple[str | None, int | None, int | None]:
        """返回摘要正文及其覆盖的首尾消息 ID。"""
        query = select(
            AgentSession.summary, AgentSession.summary_start_id, AgentSession.summary_end_id
        ).where(AgentSession.id == self.session_id)
        async with session_factory() as db:
            summary, start_id, end_id = (await db.execute(query)).one()
            return summary, start_id, end_id

    async def save_summary(self, summary: str, start_id: int, end_id: int) -> None:
        if not summary.strip() or start_id > end_id:
            raise ValueError("摘要不能为空，起始消息不能晚于结束消息")
        async with session_factory.begin() as db:
            boundaries = select(Message.id).where(
                Message.session_id == self.session_id, Message.id.in_([start_id, end_id])
            )
            if set(await db.scalars(boundaries)) != {start_id, end_id}:
                raise ValueError("摘要的起止消息必须属于当前会话")
            await db.execute(
                update(AgentSession)
                .where(AgentSession.id == self.session_id)
                .values(summary=summary, summary_start_id=start_id, summary_end_id=end_id)
            )

    async def add_token_usage(self, tokens: int) -> None:
        if tokens < 0:
            raise ValueError("Token 用量不能为负数")
        async with session_factory.begin() as db:
            await db.execute(
                update(Task)
                .where(Task.id == self.task_id, Task.session_id == self.session_id)
                .values(token_usage=Task.token_usage + tokens)
            )
