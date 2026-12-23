"""通过 Responses API 发送一次非流式请求，供主对话和历史摘要共用。"""

from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI

from .config import SessionConfig


@dataclass(slots=True)
class ModelReply:
    output: list[dict[str, Any]]
    status: str
    usage: dict[str, Any] | None
    incomplete_reason: str | None
    error: dict[str, Any] | None


async def request_model(
    config: SessionConfig,
    input_items: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    summary: bool = False,
) -> ModelReply:
    """使用本轮配置发送准备好的输入，按服务返回的顺序保留输出项。"""
    params: dict[str, Any] = {
        "model": config.compress_model if summary else config.model,
        "input": input_items,
        "store": False,
    }
    if not summary:
        # 主对话由本地历史续接；推理模型需要随输出返回可回传的推理项。
        params["include"] = ["reasoning.encrypted_content"]
        if tools:
            params.update(tools=tools, tool_choice="auto")
        if config.reasoning_effort is not None:
            params["reasoning"] = {"effort": config.reasoning_effort}

    # SDK 从 Worker 的环境变量读取密钥和服务地址。
    async with AsyncOpenAI() as client:
        response = await client.responses.create(**params)

    if response.status is None:
        raise ValueError("模型服务返回的响应缺少 status")
    return ModelReply(
        output=[item.to_dict(mode="json") for item in response.output],
        status=response.status,
        usage=response.usage.to_dict() if response.usage is not None else None,
        incomplete_reason=response.incomplete_details.reason if response.incomplete_details else None,
        error=response.error.to_dict() if response.error else None,
    )
