"""CS2 Demo 分析 MCP Server 的 stdio 启动器。

设计目的：
1. 让 DSH 的 @deepseek-ai/dsh-mcp-client 只需配置一条 stdio 命令即可接入；
2. 自动补齐 Windows 上 --target 安装 pywin32 时缺失的 pywintypes313.pyd；
3. 支持通过环境变量指定离线依赖目录、Demo 目录与缓存目录，不写入其他工作目录；
4. 保持 stdout 为纯 MCP JSON-RPC 流，所有诊断信息只写 stderr。

环境变量：
  CS2AGENT_PYDEPS     离线 Python 依赖目录（分号分隔，含 mcp/awpy/pandas/pywin32）
  CS2AGENT_DATA_DIR   缓存与输出目录（默认 <bundle>/data）
  DEMO_DIR            .dem 文件目录
  CS2AGENT_ENV_FILE   可选 .env 文件路径（DeepSeek API Key 等）
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

BUNDLE_ROOT = Path(__file__).resolve().parent.parent
if str(BUNDLE_ROOT) not in sys.path:
    sys.path.insert(0, str(BUNDLE_ROOT))


def _ensure_pywintypes_pyd() -> None:
    """pywin32 的 wheel 只带 pywintypes313.dll，安装脚本会复制为 .pyd。

    离线 --target 部署没有执行安装脚本，这里在可写目录里补上该扩展模块。
    """
    if sys.platform != "win32":
        return
    suffix = f"pywintypes{sys.version_info.major}{sys.version_info.minor}"
    deps = [p.strip() for p in os.environ.get("CS2AGENT_PYDEPS", "").split(os.pathsep) if p.strip()]
    deps.append(str(BUNDLE_ROOT / ".pydeps"))
    for dep in deps:
        dll = Path(dep) / "pywin32_system32" / f"{suffix}.dll"
        if not dll.is_file():
            continue
        # 优先写到可写的数据目录，避免依赖安装目录只读/受沙箱保护。
        candidates = [
            Path(os.environ.get("CS2AGENT_DATA_DIR", str(BUNDLE_ROOT / "data"))) / "runtime",
            BUNDLE_ROOT / "runtime",
            Path(dep),
        ]
        for target_dir in candidates:
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                pyd = target_dir / f"{suffix}.pyd"
                if not pyd.is_file():
                    shutil.copyfile(dll, pyd)
            except OSError as exc:
                print(f"[cs2-demo-mcp] skip {target_dir}: {exc}", file=sys.stderr)
                continue
            if str(target_dir) not in sys.path:
                sys.path.insert(0, str(target_dir))
            return
        return


def main() -> None:
    _ensure_pywintypes_pyd()
    # 必须先导入 cs2agent.config：它负责注册离线依赖搜索路径并创建数据目录。
    from cs2agent import config  # noqa: F401
    from cs2agent import mcp_server
    print(f"[cs2-demo-mcp] starting, demo_dir={config.DEMO_DIR}", file=sys.stderr)
    mcp_server.mcp.run()


if __name__ == "__main__":
    main()
