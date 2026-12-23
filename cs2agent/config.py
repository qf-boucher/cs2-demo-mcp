"""全局配置：路径、环境变量加载。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

def _register_pydeps(base: Path) -> None:
    """注册 --target 安装的离线依赖（含 pywin32 的 .pth 手工补偿）。"""
    if not base.is_dir():
        return
    for _sub in ("", "win32", "win32/lib", "pythonwin", "pywin32_system32"):
        _d = base / _sub if _sub else base
        if _d.is_dir() and str(_d) not in sys.path:
            sys.path.insert(0, str(_d))
    _dll = base / "pywin32_system32"
    if _dll.is_dir() and hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(str(_dll))
        except OSError:
            pass


def load_env() -> None:
    env = Path(os.environ.get("CS2AGENT_ENV_FILE", ROOT / ".env"))
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env()

# 运行时即可通过环境变量指定离线依赖目录（支持分号分隔多个目录），
# 未指定时沿用项目内的 .pydeps。
_pydeps_env = os.environ.get("CS2AGENT_PYDEPS", "")
for _entry in ([p for p in _pydeps_env.split(os.pathsep) if p.strip()]
               if _pydeps_env else [str(ROOT / ".pydeps")]):
    _register_pydeps(Path(_entry.strip()))

# 缓存/输出目录：支持重定向到用户数据目录，避免写入插件安装目录或论文归档。
DATA = Path(os.environ.get("CS2AGENT_DATA_DIR", ROOT / "data"))
CACHE = DATA / "cache"
OUT = DATA / "out"
FIG = DATA / "figures"
BASELINE_DIR = DATA / "baseline"

for _p in (DATA, CACHE, OUT, FIG, BASELINE_DIR):
    _p.mkdir(parents=True, exist_ok=True)

DEMO_DIR = Path(os.environ.get("DEMO_DIR", ""))
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")

# 可选：案例对象（用于解析“我 / 本人 / 我的”等第一人称指代）与主实验 Demo。
# 公开版本不内置任何个人信息或 Demo 文件名，由使用者通过环境变量配置。
OWNER_NAME = os.environ.get("CS2AGENT_OWNER_NAME", "").strip()
_owner_steamid = os.environ.get("CS2AGENT_OWNER_STEAMID", "").strip()
OWNER_STEAMID = int(_owner_steamid) if _owner_steamid.isdigit() else 0
_main_demos = os.environ.get("CS2AGENT_MAIN_DEMOS", "").replace(";", ",")
MAIN_DEMOS = [x.strip() for x in _main_demos.split(",") if x.strip()]

DATASETS = ["rounds", "kills", "damages", "grenades", "smokes", "fires", "blinds", "shots",
            "item_events", "players", "round_economy", "bomb"]
