"""准备本轮共用的内容，并在每次请求前接上最新的会话历史。"""

import json
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from typing import Any

from .config import SessionConfig
from .model_client import request_model
from .prompt import SUMMARY_PROMPT, SYSTEM_PROMPT
from .store import TOOL_PREVIEW_CHARS, AgentStore, StoredItem
from .tools.spec import ToolSpec


ENVIRONMENT_DESCRIPTION = (
    "所有工具都在允许联网的 Linux 容器内执行，run_command 使用 /bin/sh。"
    "工作目录为 /workspace，调用工具时优先使用相对路径。"
    "任务暂停或结束后，只保留 /workspace 中的文件。"
)
EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class ContextLimitError(ValueError):
    """请求太长或摘要不可用，编排器应报告原因。"""


def _estimated_tokens(items: list, tools: list) -> int:
    # 对兼容端点做本地粗估：每三个 UTF-8 字节约一个 token。
    payload = json.dumps({"input": items, "tools": tools}, ensure_ascii=False, separators=(",", ":"))
    return (len(payload.encode("utf-8")) + 2) // 3


def _whole_groups_before(records: list[StoredItem], stop: int) -> int:
    """取 stop 之前最近的完整边界，保留跨过边界的回复及其全部工具结果。"""
    cut = 0
    pending = set()
    for i in range(stop):
        row = records[i]
        if row.item.get("type") == "function_call":
            pending.add(row.item["call_id"])
        elif row.item.get("type") == "function_call_output":
            pending.discard(row.item["call_id"])
        end = i + 1
        same_reply = row.response_id and end < len(records) and row.response_id == records[end].response_id
        if not pending and not same_reply:
            cut = end
    return cut


def _summary_item(summary: str) -> dict[str, str]:
    return {"role": "assistant", "content": f"之前的对话摘要：\n{summary}"}


class TurnContext:
    """每个 turn 创建一次。审批后重新启动时，从数据库恢复摘要和历史。"""

    def __init__(
        self, config: SessionConfig, store: AgentStore, tools: Mapping[str, ToolSpec],
        turn_start_id: int, *, project_instructions: str | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.turn_start_id = turn_start_id
        self.on_event = on_event
        self.prefix = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "developer", "content": ENVIRONMENT_DESCRIPTION},
        ]
        if config.load_project_instructions and project_instructions:
            self.prefix.append({"role": "user", "content": project_instructions})
        self.tool_schemas = [deepcopy(tools[name].schema) for name in sorted(tools)]
        self.history: list[StoredItem] = []

    @property
    def last_item_id(self) -> int:
        return self.history[-1].item_id if self.history else 0

    async def _read_new_items(self) -> None:
        if self.history:
            self.history.extend(await self.store.load_items(after_id=self.last_item_id))
            return

        # 首次构建请求时，只加载摘要尚未覆盖的历史。
        self.summary, start_id, end_id = await self.store.load_summary()
        records = await self.store.load_items(after_id=end_id or 0)
        for index, record in enumerate(records):
            if record.item_id == self.turn_start_id and record.item.get("role") == "user":
                self.turn_start = index
                break
        else:
            raise ValueError("本轮起点必须是当前会话中尚未总结的用户消息")
        self.history = records
        self.summary_start_id = start_id or records[0].item_id

    async def build_request(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """接上新消息，按本轮预算准备 input 和 tools。"""
        await self._read_new_items()
        budget = self.config.context_token_limit * 9 // 10
        header = self.prefix + ([_summary_item(self.summary)] if self.summary else [])
        items = header + [record.item for record in self.history]
        if _estimated_tokens(items, self.tool_schemas) <= budget:
            return deepcopy(items), deepcopy(self.tool_schemas)

        recent = max(0, len(self.history) - self.config.keep_recent_messages)
        preview_end = _whole_groups_before(self.history, recent)
        self._shorten_tool_outputs(preview_end)
        items = header + [record.item for record in self.history]
        if _estimated_tokens(items, self.tool_schemas) > budget:
            items = await self._summarize_old_history(preview_end, budget)
        return deepcopy(items), deepcopy(self.tool_schemas)

    def _shorten_tool_outputs(self, preview_end: int) -> None:
        for record in self.history[:preview_end]:
            item = record.item
            if record.output_is_preview or item.get("type") != "function_call_output":
                continue
            if len(item["output"]) > TOOL_PREVIEW_CHARS:
                preview = item["output"][:TOOL_PREVIEW_CHARS]
                record.item = {**item, "output": f"{preview}\n[原文见记录 {record.item_id}]"}
                record.output_is_preview = True

    async def _summarize_old_history(self, preview_end: int, budget: int) -> list[dict[str, Any]]:
        cut = _whole_groups_before(self.history, min(self.turn_start, preview_end))
        required = self.prefix + [record.item for record in self.history[cut:]]
        if not cut or _estimated_tokens(required, self.tool_schemas) > budget:
            raise ContextLimitError("本轮任务、近期历史或固定指令和工具已占满预算，无法通过总结旧历史腾出空间")

        summary = await self._request_summary(self.history[:cut], budget)
        # 等待摘要时可能收到新的用户补充。确认最终请求放得下，再保存摘要。
        await self._read_new_items()
        items = self.prefix + [_summary_item(summary)] + [record.item for record in self.history[cut:]]
        if _estimated_tokens(items, self.tool_schemas) > budget:
            raise ContextLimitError("加入新摘要后，请求仍然超过本轮预算")
        await self.store.save_summary(summary, self.summary_start_id, self.history[cut - 1].item_id)
        self.summary = summary
        del self.history[:cut]
        self.turn_start -= cut
        return items

    async def _request_summary(self, records: list[StoredItem], budget: int) -> str:
        # 摘要模型只读历史资料，不需要解读主模型的不透明推理项。
        history = [record.item for record in records if record.item.get("type") != "reasoning"]
        material = {"已有摘要": self.summary, "旧历史": history}
        summary_input = [
            {"role": "system", "content": SUMMARY_PROMPT},
            {"role": "user", "content": json.dumps(material, ensure_ascii=False, separators=(",", ":"))},
        ]
        if _estimated_tokens(summary_input, []) > budget:
            raise ContextLimitError("一次摘要请求放不下已有摘要和选中的旧历史")
        if self.on_event is not None:
            await self.on_event({
                "type": "summary_started", "session_id": self.store.session_id, "model": self.config.compress_model,
            })
        reply = await request_model(self.config, summary_input, summary=True)
        if reply.usage and reply.usage.get("total_tokens"):
            await self.store.add_token_usage(reply.usage["total_tokens"])
        if reply.status != "completed":
            reason = reply.incomplete_reason or (reply.error or {}).get("message") or reply.status
            raise ContextLimitError(f"摘要未完成：{reason}")
        summary = "\n".join(
            part["text"] for item in reply.output if item.get("type") == "message"
            for part in item["content"] if part.get("type") == "output_text"
        ).strip()
        if not summary:
            raise ContextLimitError("摘要模型没有返回摘要正文")
        return summary
