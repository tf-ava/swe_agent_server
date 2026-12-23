from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt


class SessionConfig(BaseModel):
    """创建会话时保存的默认设置，不包含服务地址或密钥。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(default="gpt-5-mini", min_length=1)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    compress_model: str = Field(default="gpt-5-mini", min_length=1)
    context_token_limit: PositiveInt = 120_000
    keep_recent_messages: PositiveInt = 12
    max_steps: PositiveInt = 15
    auto_approve_level: Literal["none", "low", "medium", "high"] = "low"
    load_project_instructions: bool = True
    enabled_builtin_tools: tuple[str, ...] = (
        "read_file", "write_file", "list_dir", "patch_check", "delete_file",
        "inspect_project", "search_text", "git_status", "git_diff", "run_command",
    )
