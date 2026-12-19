"""Exercise the real HTTP server with the live schematic backend and a fake editor."""
import json
import threading
import time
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


def rpc(method, params=None, token="test-token", origin=None, sid=None, http="POST", request_id=1):
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    if sid:
        headers["Mcp-Session-Id"] = sid
    if origin:
        headers["Origin"] = origin
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    request = urllib.request.Request(mcp.url(), method=http, headers=headers,
                                     data=None if http == "DELETE" else json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=5) as response:
        if http == "DELETE" or request_id is None:
            return response.status
        data = json.load(response)
        if method == "initialize":
            data["sid"] = response.headers.get("Mcp-Session-Id")
        return data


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


def test_presence_guidance_and_delete(server):
    info = {"clientInfo": {"name": "Codex"}}
    one, two = rpc("initialize", info), rpc("initialize", info)
    assert one["sid"] and one["sid"] != two["sid"]
    assert "Visual editing is ON" in one["result"]["instructions"]
    status = rpc("kigad/status")["result"]
    assert status["visual_editing"] and not status["call_in_flight"]
    assert len({a["color"] for a in status["agents"] if a["state"] == "Connected"}) == 2
    tools = rpc("tools/list", sid=one["sid"])["result"]["tools"]
    assert all("agent_name" in t["inputSchema"]["properties"] for t in tools)
    args = {"name": "get_schematic_layout", "arguments": {"agent_name": "Power"}}
    result = rpc("tools/call", args, sid=one["sid"])["result"]
    assert "Visual editing is ON" in result["content"][-1]["text"]
    assert any(r["agent"].startswith("Power") and r["action"].startswith("Inspect") and r["path"]
               for r in mcp.activity.rows())
    assert rpc(None, sid=two["sid"], http="DELETE") == 200
    with pytest.raises(urllib.error.HTTPError) as error:
        rpc("ping", sid=two["sid"])
    assert error.value.code == 404
    assert rpc("ping", sid=one["sid"])["result"] == {}


def test_default_and_live_opt_out(server, tmp_path, monkeypatch):
    monkeypatch.setenv("KIGAD_HOME", str(tmp_path))
    assert config.Config.load().visual_editing
    config._write({"mcp": True})
    assert config.Config.load().visual_editing
    sid = rpc("initialize")["sid"]
    for enabled in (False, True):
        config.save_settings(visual_editing=enabled)
        config.save_settings(schematic_mcp=True, schematic_mcp_port=mcp.port())
        cfg = config.Config.load()
        assert cfg.visual_editing == enabled and cfg.mcp
        cfg.mcp_token = "test-token"
        mcp.apply(schematic_mcp.settings(cfg))
        assert rpc("kigad/status", sid=sid)["result"]["visual_editing"] == enabled
        result = rpc("tools/call", {"name": "get_context"}, sid=sid)["result"]
        assert len(result["content"]) == (2 if enabled else 1)


def test_cancel_pending_and_reject_switched_sheet(server):
    backend, env = server
    first = rpc("initialize")["sid"]
    second = rpc("initialize")["sid"]
    entered, finish = threading.Event(), threading.Event()

    def hold(*args):
        entered.set()
        finish.wait(4)
        return False

    env["confirm"] = hold
    results = {}
    args = {"name": "edit_schematic", "arguments": {"remove_ids": [WIRE]}}

    def run(key, sid):
        results[key] = rpc("tools/call", args, sid=sid)["result"]

    a = threading.Thread(target=run, args=("first", first))
    b = threading.Thread(target=run, args=("second", second))
    a.start()
    try:
        assert entered.wait(1)
        b.start()
        deadline = time.monotonic() + 2
        while len(mcp.activity.calls) != 2 and time.monotonic() < deadline:
            time.sleep(.005)
        assert rpc("kigad/status")["result"]["queued_calls"] == 1
        assert rpc("notifications/cancelled", {"requestId": 1}, sid=second, request_id=None) == 202
    finally:
        finish.set()
        a.join(3)
        b.join(3)
    assert "declined" in results["first"]["content"][0]["text"].lower()
    assert "stopped" in results["second"]["content"][0]["text"]
    assert not backend.ipc.calls
    env["confirm"] = lambda *a: True
    backend.ipc.value.sheet_path = "/different/"
    rpc("tools/call", {"name": "reconnect_current_sheet"}, sid=second)
    assert "Document changed" in rpc("tools/call", args, sid=first)["result"]["content"][0]["text"]
    assert not backend.ipc.calls


def test_schematic_preview_keeps_checked_transaction(server):
    backend, _ = server
    reply = call("edit_schematic", {"texts": [{"text": "a", "at": [10, 10]}, {"text": "b", "at": [20, 20]}]})
    assert not reply["result"].get("isError")
    assert len(backend.ipc.calls) == 1 and len(backend.ipc.calls[0][2]) == 2
    row = mcp.activity.rows()[0]
    assert row["action"].startswith("Add text") and row["path"] and row["extent"][0] > 0
