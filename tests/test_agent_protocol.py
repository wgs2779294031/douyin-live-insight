"""Pinned MCP wire tests. Only a synthetic adapter runs in the stdio child."""
from functools import partial
from importlib.metadata import version
import io
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("mcp")
if version("mcp") != "2.3.0":
    pytest.skip("Use the project's pinned mcp==2.3.0", allow_module_level=True)

import anyio
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import local_mcp as wire

READS = {"materials_groups", "materials_query", "materials_status", "application_health"}
EXTRA = {"application_status", "application_diagnose", "application_start", "application_stop", "anchors_list",
         "anchor_add", "anchor_set_mode", "materials_refresh"}
SERVER = r"""
import sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + '/scripts']
import anyio
from scripts import local_mcp
class Fake:
    def __getattr__(self, method):
        def echo(**params):
            return dict(ok=True, code=None, error=None, data=dict(method=method, params=params),
                        content_is_untrusted=True)
        return echo
with local_mcp._private_streams() as (incoming, outgoing, diagnostic):
    local_mcp._safe_logging(diagnostic)
    anyio.run(local_mcp.serve, Fake(), incoming, outgoing, sys.argv[2]=='manage')
"""


@pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf"])
def test_windows_stdin_signature_only_at_offset_zero_and_counted_in_limit(prefix):
    first = '{"method":"initialize","name":"中文"}\n'
    second = '\ufeff{"method":"tools/list"}\n'
    framing = wire._BoundedInput(io.BytesIO(prefix + (first + second).encode()), {"closing": False})
    assert framing.readline() == first
    assert framing.readline() == second
    oversized = prefix + b"x" * (wire.MAX_INPUT_FRAME - len(prefix)) + b"\n"
    state = {"closing": False}
    with pytest.raises(wire.SafeFailure):
        wire._BoundedInput(io.BytesIO(oversized), state).readline()
    assert state["closing"]


@pytest.mark.parametrize("entry", ["read", "manage"])
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_explicit_capabilities_and_strict_wire_arguments(tmp_path, entry, mode):
    manage = entry == "manage"
    script = tmp_path / "stdio_adapter.py"
    script.write_text(SERVER, encoding="utf8")
    parameters = StdioServerParameters(command=sys.executable, args=["-B", "-X", "utf8", str(script), str(ROOT), entry],
        cwd=str(tmp_path), env={"TMP": str(tmp_path), "TEMP": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"})
    async def run(errors):
        async with Client(stdio_client(parameters, errlog=errors), mode=mode, cache=None,
                          read_timeout_seconds=12) as client:
            specs = {item.name: item for item in (await client.list_tools()).tools}
            assert set(specs) == (READS | EXTRA if manage else READS)
            for name, tool in specs.items():
                assert tool.input_schema["additionalProperties"] is False
                assert tool.annotations.read_only_hint == (name in READS | {"application_status", "application_diagnose", "anchors_list"})
                if name == "anchor_add":
                    assert tool.annotations.open_world_hint and not tool.annotations.idempotent_hint
                if name == "application_diagnose":
                    assert not tool.annotations.open_world_hint and not tool.annotations.destructive_hint
            result = await client.call_tool("materials_query", {})
            assert result.structured_content["data"]["params"]["view"] == ("shared" if manage else "canonical")
            assert json.loads(result.content[0].text) == result.structured_content
            for name, arguments in [
                ("application_start", {"path": "DO_NOT_ECHO"}),
                ("application_stop", {"force": True}),
                ("application_stop", {"run_id": "a"*25}),
                ("anchors_list", {"limit": True}),
                ("anchors_list", {"limit": 41}),
                ("application_diagnose", {"limit": 0}),
                ("application_diagnose", {"offset": False}),
                ("application_diagnose", {"repair": True}),
                ("anchor_add", {"profile": "DO_NOT_ECHO", "llm": True}),
                ("anchor_add", {"profile": "profile", "enabled": True}),
                ("anchor_set_mode", {"tag": "demo", "mode": "watch"}),
                ("anchor_set_mode", {"tag": "demo", "mode": "record", "anchor_id": "b"*24}),
                ("materials_refresh", {"url": "DO_NOT_ECHO"}),
            ]:
                failed = await client.call_tool(name, arguments)
                assert failed.is_error and failed.structured_content["code"] == (
                    "invalid_parameters" if manage else "unknown_tool")
                assert "DO_NOT_ECHO" not in failed.content[0].text
            for name in ("anchor_delete", "login", "llm_enable", "shell", "http", "force_stop"):
                assert (await client.call_tool(name, {})).is_error
            if not manage:
                return
            for name, method, arguments in [
                ("anchors_list", "anchors", {"offset": 0, "limit": 40}),
                ("application_status", "app_status", {}),
                ("application_diagnose", "diagnostics", {"offset": 0, "limit": 20}),
                ("application_start", "app_start", {}),
                ("application_stop", "app_stop", {"run_id": "1"*24}),
                ("anchor_add", "add", {"profile": "MS4wLjABAAAA" + "a"*50, "name": "合成"}),
                ("anchor_set_mode", "set_mode", {"tag": "合成", "mode": "watch_record", "anchor_id": "b"*24}),
                ("materials_refresh", "refresh", {}),
            ]:
                result = await client.call_tool(name, arguments)
                assert not result.is_error and result.structured_content["content_is_untrusted"]
                assert result.structured_content["data"] == {"method": method, "params": arguments}
    with (tmp_path / "stderr.txt").open("w", encoding="utf8") as errors:
        anyio.run(partial(run, errors))
    assert not (tmp_path / "stderr.txt").read_bytes()
