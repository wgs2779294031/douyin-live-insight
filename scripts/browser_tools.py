"""Portable paths and process settings for the repository's CDP helpers; importing performs no I/O."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def node_binary() -> str:
    return os.environ.get("NODE_BIN") or os.environ.get("WATCH_NODE") or shutil.which("node") or "node"


def cdp_script() -> Path:
    """Use the bundled bridge, with an explicit per-machine override if needed."""
    override = os.environ.get("CDP_SCRIPT")
    return Path(override).expanduser().resolve() if override else ROOT / "scripts" / "cdp.mjs"


def captures_dir() -> Path:
    override = os.environ.get("WB_CAPTURES_DIR")
    return Path(override).expanduser().resolve() if override else ROOT / "data" / "captures"


def resolve_capture(path: str) -> Path:
    p = Path(path)
    if p.is_file():
        return p
    if not p.is_absolute():
        for candidate in (captures_dir() / p,
                          Path(".browser_bridge") / "captures" / p.name):
            if candidate.is_file():
                return candidate
    raise FileNotFoundError("抓包文件不存在；请提供完整路径或设置 WB_CAPTURES_DIR")


def cdp_env() -> dict[str, str]:
    return dict(os.environ, CDP_PORT=os.environ.get("CDP_PORT", "9222"),
                CDP_TARGET_URL="live.douyin.com")


def capture_path(name: str) -> Path:
    directory = captures_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


def capture_feed(out: Path, env, wait_ms, timeout, *, node, bridge):
    # 首页才有 feed。在直播间直接 reload 只能拿到空结果。
    def run(*args, timeout):
        subprocess.run([node(), str(bridge()), *args], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    run("goto", "https://live.douyin.com/", timeout=60)
    run("net", "/webcast/feed/", str(out), str(wait_ms), "reload", timeout=timeout)
