"""通过官方 MCP Python SDK 以 stdio 协议验证本插件的启动器。

用法：
  python -X utf8 tools/verify_stdio.py
环境变量（可选，也可写入 tools/local_env.json，该文件已 gitignore）：
  CS2AGENT_PYDEPS    依赖目录，请设置为本机 .pydeps 路径（见 config.example.yml）
  CS2AGENT_DATA_DIR  缓存目录
  DEMO_DIR           Demo 目录
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_local_env_path = ROOT / "tools" / "local_env.json"
_local_env = json.loads(_local_env_path.read_text(encoding="utf-8")) if _local_env_path.is_file() else {}
PYDEPS = os.environ.get("CS2AGENT_PYDEPS", _local_env.get("CS2AGENT_PYDEPS", ""))
DATA_DIR = os.environ.get("CS2AGENT_DATA_DIR", _local_env.get("CS2AGENT_DATA_DIR", ""))
DEMO_DIR = os.environ.get("DEMO_DIR", _local_env.get("DEMO_DIR", ""))

# 让本进程也能 import mcp 客户端库
for _sub in ("", "win32", "win32/lib", "pythonwin", "pywin32_system32"):
    _d = Path(PYDEPS) / _sub if _sub else Path(PYDEPS)
    if _d.is_dir() and str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402


async def main() -> None:
    env = dict(os.environ)
    env.update({
        "CS2AGENT_PYDEPS": PYDEPS,
        "CS2AGENT_DATA_DIR": DATA_DIR,
        "DEMO_DIR": DEMO_DIR,
        "PYTHONUTF8": "1",
    })
    for _k, _v in _local_env.items():
        if _k.startswith("CS2AGENT_") and _k not in ("CS2AGENT_PYDEPS", "CS2AGENT_DATA_DIR"):
            env.setdefault(_k, str(_v))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-X", "utf8", "-B", str(ROOT / "runtime" / "launcher.py")],
        cwd=str(ROOT),
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            si = getattr(init, "server_info", None) or getattr(init, "serverInfo")
            print("server:", si.name, si.version)
            print("tools:", len(names), names)
            r1 = await session.call_tool("list_demos", {"limit": 3})
            d1 = json.loads(r1.content[0].text)
            print("list_demos ->", d1["status"], "count", d1["data"]["count"])
            if d1["data"]["demos"]:
                demo = d1["data"]["demos"][0]["file"]
                r2 = await session.call_tool("load_demo", {"demo": demo})
                d2 = json.loads(r2.content[0].text)
                print("load_demo ->", d2["status"], "map", d2["data"].get("map"))


if __name__ == "__main__":
    asyncio.run(main())
