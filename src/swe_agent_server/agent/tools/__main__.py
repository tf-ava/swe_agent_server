"""从标准输入读取一次工具调用，将执行结果写到标准输出。"""

import asyncio
import json
import sys
from pathlib import Path

from .catalog import BUILTIN_TOOLS
from .execution import format_tool_output
from .process import run_process
from .spec import ToolEnvironment


async def main() -> None:
    call = json.load(sys.stdin)
    call_id = call["call_id"]
    spec = BUILTIN_TOOLS.get(call["name"])
    if spec is None:
        output = format_tool_output(call_id, {"success": False, "error": "未知工具"})
    else:
        environment = ToolEnvironment(Path("/workspace"), run_process)
        output = await spec.execute(environment, call_id, call["arguments"])
    json.dump(output, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    asyncio.run(main())
