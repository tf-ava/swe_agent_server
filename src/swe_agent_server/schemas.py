import re
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, Json, SecretStr, StrictBool, StringConstraints, field_validator

from .models import TaskStatus


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    password: SecretStr


class UserInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class CurrentUser(UserInfo):
    created_at: datetime
    daily_task_limit: int
    daily_tasks_remaining: int
    active_task_limit: int
    active_task_count: int


class AccessToken(BaseModel):
    access_token: str
    token_type: str = "bearer"


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ProjectCreate(BaseModel):
    name: Name | None = None
    repo_url: str

    @field_validator("repo_url")
    @classmethod
    def github_url(cls, value: str) -> str:
        url = value.strip().removesuffix("/")
        if not re.fullmatch(r"https://github\.com/[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", url):
            raise ValueError("请填写 GitHub HTTPS 仓库地址，例如 https://github.com/owner/repo")
        if url.rsplit("/", 1)[-1].removesuffix(".git") in {"", ".", ".."}:
            raise ValueError("仓库名称无效")
        return url


class ProjectInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    repo_url: str
    created_at: datetime


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name


class SessionInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    name: str
    created_at: datetime
    updated_at: datetime


class CurrentTask(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: TaskStatus


class SessionDetail(SessionInfo):
    current_task: CurrentTask | None = None


class MessageCreate(BaseModel):
    content: Annotated[str, StringConstraints(pattern=r"\S")]


class MessageSent(BaseModel):
    task_id: int


class MessageInfo(BaseModel):
    id: int
    task_id: int
    created_at: datetime
    item: dict[str, Any]
    output_is_preview: bool


class TaskInfo(CurrentTask):
    session_id: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    token_usage: int


class ApprovalDecision(BaseModel):
    call_id: str
    approved: StrictBool


class PendingCall(BaseModel):
    call_id: str
    name: str
    # 优先解析为参数对象。格式有误时仍展示原文，用户可以拒绝调用。
    arguments: Json[dict[str, Any]] | str = Field(union_mode="left_to_right")


class TaskDetail(TaskInfo):
    result: str | None
    error: str | None
    pending_call: PendingCall | None = None
