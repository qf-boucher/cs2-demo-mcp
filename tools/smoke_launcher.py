"""无命名管道的启动冒烟测试：直接运行 launcher.py 并关闭 stdin。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_local_env_path = ROOT / "tools" / "local_env.json"
_local_env = json.loads(_local_env_path.read_text(encoding="utf-8")) if _local_env_path.is_file() else {}
env = dict(os.environ)
env.update({
    "CS2AGENT_PYDEPS": os.environ.get("CS2AGENT_PYDEPS", _local_env.get("CS2AGENT_PYDEPS", "")),
    "CS2AGENT_DATA_DIR": os.environ.get("CS2AGENT_DATA_DIR", _local_env.get("CS2AGENT_DATA_DIR", "")),
    "DEMO_DIR": os.environ.get("DEMO_DIR", _local_env.get("DEMO_DIR", "")),
    "PYTHONUTF8": "1",
})
for _k, _v in _local_env.items():
    if _k.startswith("CS2AGENT_") and _k not in ("CS2AGENT_PYDEPS", "CS2AGENT_DATA_DIR"):
        env.setdefault(_k, str(_v))
r = subprocess.run(
    [sys.executable, "-X", "utf8", "-B", str(ROOT / "runtime" / "launcher.py")],
    input=b"", capture_output=True, timeout=60, env=env, cwd=str(ROOT),
)
print("returncode:", r.returncode)
print("stdout:", r.stdout.decode("utf-8", "replace")[:1000])
print("stderr:", r.stderr.decode("utf-8", "replace")[:3000])

check = (
    "import sys, json; "
    f"sys.path.insert(0, {str(ROOT)!r}); "
    "sys.path.insert(0, " + repr(str(ROOT / "runtime")) + "); "
    "import runtime.launcher as L; L._ensure_pywintypes_pyd(); "
    "from cs2agent import config, mcp_server; "
    "d = json.loads(mcp_server.list_demos(limit=3)); "
    "print('list_demos:', d['status'], d['data']['count']); "
    "f = d['data']['demos'][0]['file']; "
    "m = json.loads(mcp_server.load_demo(f)); "
    "print('load_demo:', m['status'], m['data'].get('map'))"
)
r2 = subprocess.run(
    [sys.executable, "-X", "utf8", "-B", "-c", check],
    capture_output=True, timeout=120, env=env, cwd=str(ROOT),
)
print("tool check returncode:", r2.returncode)
print("tool check stdout:", r2.stdout.decode("utf-8", "replace")[:1000])
print("tool check stderr:", r2.stderr.decode("utf-8", "replace")[:1500])
