"""Exercise the real .NET stdio entry with a tiny offline, synthetic installation.

No browser, model or system service. The install uses the test interpreter's
standard library and pinned dependencies, never the end user's installation.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_customer_install import ROOT, build_toy, install, owned_new_root


def _files():
    base = Path(sys.base_prefix)
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    runtime = {}
    for name in ("python.exe", version + ".dll", "python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        if (base / name).is_file():
            runtime["runtime/python/" + name] = (base / name).read_bytes()
    # Do not inherit the working directory, PYTHONPATH or checkout as import locations.
    paths = [str(p) for item in sys.path if item and (p := Path(item)).is_absolute()
             and (p.is_relative_to(base) or p.is_relative_to(Path(sys.prefix)))]
    runtime["runtime/python/" + version + "._pth"] = ("\n".join(paths) + "\n").encode("utf-8")
    program = json.loads((ROOT / "baseline/customer-program-files.json").read_bytes())
    for row in program["files"]:
        path = row["path"]
        if path.endswith(".py"):
            runtime["app/" + path] = (ROOT / path).read_bytes()
    return runtime


@pytest.mark.skipif(os.name != "nt" or not os.environ.get("DLI_TEST_ROOT"), reason="needs a Windows test root")
def test_mcp_check_both_entries(tmp_path):
    launchers = Path(os.environ["DLI_TEST_ROOT"]) / "launchers"
    fixture = build_toy(tmp_path, extras=_files(), launchers=launchers)
    target = fixture["target"]
    # Even a misrouted probe must not discover a system browser.
    browser = tmp_path / "no-browser.exe"
    browser.touch(exist_ok=False)
    result = install(fixture, browser=browser)
    assert result["ok"], result["code"]
    private = [target / "state" / name for name in ("anchors.json", "config.json")]
    before = [p.read_bytes() for p in private]
    entry = target / "entry/CustomerLauncher.exe"

    def check(profile, *extra):
        return subprocess.run([entry, "mcp-check", "--target", target, "--profile", profile, *extra],
                              cwd=tmp_path, input=b"", capture_output=True, timeout=55, check=False)

    ledger = target / ".gate/spawn-ledger.json"
    ids = set()
    for profile, probe, count in (("mcp", "materials_status", 4), ("mcp-manage", "application_status", 12)):
        result = check(profile)
        assert result.returncode == 0 and result.stderr == b"", result.stderr
        assert json.loads(result.stdout) == dict(ok=True, code="mcp_ready", profile=profile,
                                                 tool_count=count, probe=probe)
        # The next connection prunes previous receipts. Inspect each after EOF.
        rows = json.loads(ledger.read_bytes())
        assert rows["active"] == []
        last = rows["recent"][-1]
        assert last["mode"] == "mcp" and last["phase"] == "child_exited"
        ids.add(last["id"])
    assert len(ids) == 2
    saved = ledger.read_bytes()
    for args in (("start",), ("mcp", "--open"), ("mcp-manage", "--profile", "mcp")):
        result = check(*args)
        assert result.returncode != 0 and b"mcp_ready" not in result.stdout
    assert [p.read_bytes() for p in private] == before
    assert not (target / "state/data/.local_app/browser-profile").exists()
    assert ledger.read_bytes() == saved
    gate = json.loads(subprocess.check_output([entry, "gate-status", "--target", target], cwd=tmp_path, timeout=15))
    assert gate["state"] == "ready" and gate["active_count"] == gate["unknown_count"] == gate["settling_count"] == 0
