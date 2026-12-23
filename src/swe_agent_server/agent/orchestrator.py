"""推进一轮对话，按顺序保存模型回复和工具结果。"""

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..models import TaskStatus
from ..sandbox import DockerSandbox
from .config import SessionConfig
from .context import EventCallback, TurnContext
from .model_client import request_model
from .store import AgentStore
from .tools.catalog import select_builtin_tools
from .tools.execution import format_tool_output
from .tools.spec import ToolSpec


_RISK = {"none": 0, "low": 1, "medium": 2, "high": 3}
ToolCall = tuple[int, dict[str, Any]]


@dataclass(slots=True)
class TurnResult:
    status: TaskStatus
    message: str | None = None
    pending_turn: dict[str, int] | None = None
    last_item_id: int = 0
    steps: int = 0


async def run_turn(
    store: AgentStore, config: SessionConfig, sandbox: DockerSandbox,
    *, steps: int = 0, project_instructions: str | None = None, on_event: EventCallback | None = None,
) -> TurnResult:
    """处理补充消息时沿用本轮起点和已用步数。"""
    turn_start_id = await store.get_turn_start_id()
    return await _run_loop(store, config, sandbox, turn_start_id, project_instructions, on_event, steps=steps)


async def resume_turn(
    store: AgentStore, config: SessionConfig, sandbox: DockerSandbox,
    pending: dict[str, int], *, approved: bool | None,
    project_instructions: str | None = None, on_event: EventCallback | None = None,
) -> TurnResult:
    """审批决定只适用于当前调用，后续调用仍按本轮配置判断。"""
    if not isinstance(approved, bool):
        raise ValueError("缺少审批决定")
    return await _run_loop(
        store, config, sandbox, pending["turn_start_id"], project_instructions, on_event,
        pending=pending, approved=approved,
    )


async def _run_loop(
    store: AgentStore, config: SessionConfig, sandbox: DockerSandbox,
    turn_start_id: int, project_instructions: str | None, on_event: EventCallback | None,
    *, steps: int = 0, pending: dict[str, int] | None = None, approved: bool | None = None,
) -> TurnResult:
    calls: deque[ToolCall] = deque()
    approved_id = None
    try:
        if pending is not None:
            steps = pending["steps"]
            remaining = await store.load_remaining_calls(pending["pending_call_item_id"])
            calls.extend((record.item_id, record.item) for record in remaining)
            if approved:
                approved_id = pending["pending_call_item_id"]
            else:
                await _fail_current(store, calls, "用户已拒绝")
                await _skip_remaining(store, calls, "同批调用被拒绝")

        tools = select_builtin_tools(config.enabled_builtin_tools)
        context = TurnContext(
            config, store, tools, turn_start_id, project_instructions=project_instructions, on_event=on_event,
        )
        while True:
            # 先处理上次回复中的调用，步数上限只限制下一次模型请求。
            if calls:
                await _process_calls(store, sandbox, tools, config, calls, approved_id, on_event)
                if calls:
                    return TurnResult(TaskStatus.WAITING_APPROVAL, pending_turn={
                        "turn_start_id": turn_start_id,
                        "steps": steps,
                        "pending_call_item_id": calls[0][0],
                    })

            if steps >= config.max_steps:
                return TurnResult(TaskStatus.FAILED, f"已达到本轮步数上限（{config.max_steps} 步）")

            items, schemas = await context.build_request()
            if on_event is not None:
                await on_event({"type": "model_started", "session_id": store.session_id, "model": config.model})
            reply = await request_model(config, items, tools=schemas)
            steps += 1
            if reply.usage and reply.usage.get("total_tokens"):
                await store.add_token_usage(reply.usage["total_tokens"])
            ids = await store.append_response(reply.output) if reply.output else []
            calls.extend((i, item) for i, item in zip(ids, reply.output) if item["type"] == "function_call")

            if reply.status != "completed":
                reason = reply.incomplete_reason or (reply.error or {}).get("message") or reply.status
                await _skip_remaining(store, calls, "模型回复未完成")
                return TurnResult(TaskStatus.FAILED, f"模型回复未完成：{reason}")

            messages = (item for item in reply.output if item["type"] == "message")
            if not calls:
                answer = "\n".join(_message_text(item) for item in messages).strip()
                if not answer:
                    return TurnResult(TaskStatus.FAILED, "模型没有返回回答或工具调用")
                return TurnResult(TaskStatus.COMPLETED, answer, last_item_id=context.last_item_id, steps=steps)
            if on_event is not None:
                for item in messages:
                    text = _message_text(item)
                    if text:
                        await on_event({"type": "assistant_message", "session_id": store.session_id, "text": text})
    except asyncio.CancelledError:
        await _skip_remaining(store, calls, "任务已取消")
        raise
    except Exception as exc:
        await _skip_remaining(store, calls, str(exc) or type(exc).__name__)
        raise


async def skip_pending_calls(store: AgentStore, item_id: int, reason: str) -> None:
    """恢复前就已中断时，为待批调用和同批后续调用补齐结果。"""
    remaining = await store.load_remaining_calls(item_id)
    calls = deque((record.item_id, record.item) for record in remaining)
    await _skip_remaining(store, calls, reason)


def _requires_approval(spec: ToolSpec, config: SessionConfig) -> bool:
    if config.auto_approve_level == "none":
        return True
    return spec.risk_level is None or _RISK[spec.risk_level] > _RISK[config.auto_approve_level]


async def _process_calls(
    store: AgentStore, sandbox: DockerSandbox,
    tools: dict[str, ToolSpec], config: SessionConfig,
    calls: deque[ToolCall], approved_id: int | None, on_event: EventCallback | None,
) -> None:
    """按顺序移除已处理的调用，遇到待批项时将它留在队首。"""
    while calls:
        item_id, call = calls[0]
        name = call["name"]
        call_id = call["call_id"]
        spec = tools.get(name)
        if spec is None:
            await _fail_current(store, calls, f"本轮无法使用工具 {name}")
            continue
        if item_id != approved_id and _requires_approval(spec, config):
            return

        if on_event is not None:
            await on_event({
                "type": "tool_started", "session_id": store.session_id, "call_id": call_id,
                "name": name, "arguments": call["arguments"],
            })
        try:
            output = await sandbox.execute_tool(name, call_id, call["arguments"])
        except asyncio.CancelledError:
            await _fail_current(store, calls, "工具执行被取消")
            raise
        except Exception as exc:
            output = format_tool_output(call_id, {"success": False, "error": str(exc) or type(exc).__name__})

        await store.append_item(output)
        calls.popleft()
        if on_event is not None:
            await on_event({
                "type": "tool_finished", "session_id": store.session_id, "call_id": call_id,
                "result": json.loads(output["output"]),
            })


async def _fail_current(store: AgentStore, calls: deque[ToolCall], reason: str) -> None:
    _, call = calls[0]
    await store.append_item(format_tool_output(call["call_id"], {"success": False, "error": reason}))
    calls.popleft()


async def _skip_remaining(store: AgentStore, calls: deque[ToolCall], reason: str) -> None:
    while calls:
        await _fail_current(store, calls, f"{reason}，已跳过调用")


def _message_text(item: dict[str, Any]) -> str:
    parts = []
    for part in item["content"]:
        if part["type"] == "output_text":
            parts.append(part["text"])
        elif part["type"] == "refusal":
            parts.append(part["refusal"])
    return "\n".join(parts).strip()
