"""管理任务容器和会话工作目录，供 Worker 和删除接口使用。"""

import asyncio
import base64
import json
import logging
from pathlib import Path
from uuid import uuid4

from .agent.tools.process import run_process
from .config import settings


PROJECT_INSTRUCTION_LIMIT = 16_000


def _volume_name(session_id: int) -> str:
    return f"swe-agent-session-{session_id}"


async def _docker(*args: str, stdin: str | None = None, timeout: int | None = 30) -> str:
    result = await run_process(["docker", *args], cwd=Path.cwd(), timeout=timeout, stdin=stdin)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"Docker 命令执行失败，退出码 {result.returncode}")
    return result.stdout


async def remove_volume(session_id: int) -> None:
    """数据库删除已提交。清理失败时记录卷名，不影响其余会话的清理。"""
    volume = _volume_name(session_id)
    try:
        # 从未运行过任务的会话没有数据卷，-f 允许卷不存在。
        await _docker("volume", "rm", "-f", volume)
    except (OSError, RuntimeError) as exc:
        logging.warning("无法删除会话数据卷 %s：%s", volume, exc)


class DockerSandbox:
    def __init__(self, session_id: int):
        self.volume = _volume_name(session_id)
        self._container: str | None = None

    async def start(self) -> None:
        if self._container is not None:
            return
        name = f"swe-agent-task-{uuid4().hex}"
        mount = f"type=volume,source={self.volume},target=/workspace"
        start = asyncio.create_task(_docker(
            "run", "-d", "--rm", "--init", "--pull=never", "--name", name,
            "--mount", mount, "--workdir", "/workspace", settings.sandbox_image,
        ))
        try:
            await asyncio.shield(start)
        except asyncio.CancelledError:
            # 先等 Docker 完成创建，再删除容器，避免取消时留下后台进程。
            await asyncio.gather(start, return_exceptions=True)
            await _docker("rm", "-f", name)
            raise
        self._container = name

    async def _exec(self, *args: str, stdin: str | None = None, timeout: int | None = 30) -> str:
        if self._container is None:
            raise RuntimeError("沙箱尚未启动")
        return await _docker("exec", "-i", self._container, *args, stdin=stdin, timeout=timeout)

    async def clone_repository(self, repo_url: str) -> str:
        """仅首次初始化工作目录时调用，返回生成累计补丁所需的提交 ID。"""
        await self._exec("git", "clone", "--depth", "1", "--", repo_url, ".", timeout=120)
        return (await self._exec("git", "rev-parse", "HEAD")).strip()

    async def generate_patch(self, base_commit: str) -> bytes:
        """临时索引随容器删除，仓库原有的暂存区保持不变。"""
        # Docker 命令按 UTF-8 读取输出，用 Base64 保留补丁中的原始字节。
        encoded = await self._exec(
            "sh", "-ec", """
            tmp=$(mktemp -d)
            export GIT_INDEX_FILE="$tmp/index"
            git read-tree "$1"
            git add -A
            git diff --cached --binary "$1" -- > "$tmp/changes.patch"
            base64 "$tmp/changes.patch"
            """, "patch", base_commit,
        )
        return base64.b64decode(encoded)

    async def read_project_instructions(self) -> str | None:
        # 只读仓库根目录的普通文件。UTF-8 每个字符最多占四个字节。
        text = await self._exec(
            "sh", "-c",
            "if [ -f AGENTS.md ] && [ ! -L AGENTS.md ]; then "
            f"head -c {4 * (PROJECT_INSTRUCTION_LIMIT + 1)} AGENTS.md; fi",
        )
        text = text.removeprefix("\ufeff")
        if not text:
            return None
        if len(text) > PROJECT_INSTRUCTION_LIMIT:
            text = text[:PROJECT_INSTRUCTION_LIMIT] + "\n[项目指令过长，后文已截断]"
        return f"项目指令（/workspace/AGENTS.md）\n{text}"

    async def execute_tool(self, name: str, call_id: str, arguments: str) -> dict[str, str]:
        call = {"name": name, "call_id": call_id, "arguments": arguments}
        # -P 避免优先导入仓库中的同名模块。命令超时由容器内的工具控制。
        output = await self._exec(
            "python", "-P", "-m", "swe_agent_server.agent.tools",
            stdin=json.dumps(call, ensure_ascii=False), timeout=None,
        )
        return json.loads(output)

    async def close(self) -> None:
        if self._container is not None:
            await _docker("rm", "-f", self._container)
            self._container = None
