import re
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, SecretStr, StringConstraints, field_validator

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
