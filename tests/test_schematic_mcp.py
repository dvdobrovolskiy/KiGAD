"""Exercise the real HTTP server with the live schematic backend and a fake editor."""
import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from test_schematic_live import FakeIPC, WIRE
from kigad import config, mcp, schematic_mcp
from kigad.schematic_tools import Backend


@pytest.fixture
def server():
    backend = Backend(FakeIPC())
    env = {"config": SimpleNamespace(auto_approve=False), "confirm": lambda *args: True}
    mcp.stop()
    mcp.chat_busy = False
    schematic_mcp.attach(backend, lambda: env)
    assert mcp.start(0, "test-token")
    try:
        yield backend, env
    finally:
        mcp.stop()
        mcp.chat_busy = False
        mcp.init()


def rpc(method, params=None, token="test-token", origin=None):
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    if origin:
        headers["Origin"] = origin
    request = urllib.request.Request(mcp.url(), data=json.dumps({"jsonrpc": "2.0", "id": 1,
                                      "method": method, "params": params or {}}).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def call(name, args=None):
    return rpc("tools/call", {"name": name, "arguments": args or {}})


def test_schematic_identity_and_tools(server):
    info = rpc("initialize")["result"]
    assert info["serverInfo"]["name"] == "kigad-schematic"
    assert "never edits files on disk" in info["instructions"]
    tools = {tool["name"]: tool for tool in rpc("tools/list")["result"]["tools"]}
    assert set(tools) == {"get_context", "get_schematic_layout", "get_symbol", "search_symbols", "edit_schematic", "reconnect_current_sheet"}
    assert tools["get_context"]["annotations"]["readOnlyHint"]
    assert not tools["edit_schematic"]["annotations"]["readOnlyHint"]
    context = json.loads(call("get_context")["result"]["content"][0]["text"])
    assert context["live"] and context["labels"][0]["net"] == "UNSAVED"
    assert context["capabilities"]["native_undo"]
    assert call("save_board")["error"]["code"] == -32602


def test_auth_and_origin(server):
    for kwargs, status in [({"token": "wrong"}, 401), ({"origin": "https://example.com"}, 403)]:
        with pytest.raises(urllib.error.HTTPError) as error:
            rpc("tools/list", **kwargs)
        assert error.value.code == status


def test_edit_approval_busy_and_reconnect(server):
    backend, env = server
    env["confirm"] = lambda *args: False
    assert call("edit_schematic", {"remove_ids": [WIRE]})["result"]["isError"]
    assert not backend.ipc.calls
    mcp.chat_busy = True
    assert call("get_context")["result"]["isError"]
    mcp.chat_busy = False
    env["confirm"] = lambda *args: True
    result = call("edit_schematic", {"remove_ids": [WIRE]})["result"]
    assert not result.get("isError")
    assert len(backend.ipc.calls) == 1
    assert json.loads(result["content"][0]["text"])["saved"] is False
    backend.ipc.value.sheet_path = "/new-sheet/"
    assert call("get_context")["result"]["isError"]
    backend.reconnect()
    assert not call("get_context")["result"].get("isError")


def test_restart_keeps_schematic_backend(server):
    mcp.stop()
    assert mcp.start(0, "test-token")
    assert not call("get_context")["result"].get("isError")
    assert rpc("initialize")["result"]["serverInfo"]["name"] == "kigad-schematic"


def test_schematic_settings_independent_of_pcb(monkeypatch, tmp_path):
    monkeypatch.setenv("KIGAD_HOME", str(tmp_path))
    config.save_settings(mcp=True, mcp_port=7713, schematic_mcp=True, schematic_mcp_port=17714)
    cfg = config.Config.load()
    assert cfg.mcp and cfg.mcp_port == 7713
    assert cfg.schematic_mcp and cfg.schematic_mcp_port == 17714
    assert schematic_mcp.settings(cfg).mcp_token == cfg.mcp_token
    config.save_settings(schematic_mcp=False)
    assert config.Config.load().mcp
    with pytest.raises(ValueError):
        config.save_settings(schematic_mcp_port=0)


def test_external_plugin_finds_stock_libraries(monkeypatch, tmp_path):
    from kigad import libs
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("KIGAD_KICAD_VERSION", "10.0")
    monkeypatch.delenv("KICAD10_SYMBOL_DIR", raising=False)
    monkeypatch.setattr(libs, "install_share", lambda: str(tmp_path / "runtime-without-libraries"))
    monkeypatch.setattr(libs, "settings_dir", lambda: str(tmp_path / "no-settings"))
    symbols = tmp_path / "KiCad/10.0/share/kicad/symbols"
    symbols.mkdir(parents=True)
    assert libs._env("")["KICAD10_SYMBOL_DIR"] == str(symbols)
    monkeypatch.setenv("KICAD10_SYMBOL_DIR", "custom-library")
    assert libs._env("")["KICAD10_SYMBOL_DIR"] == "custom-library"
