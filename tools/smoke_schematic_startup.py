"""Verify native plugin autostart and shutdown, without launching the plugin ourselves."""
import json
import os
from pathlib import Path
import shutil
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

root = Path(__file__).resolve().parents[1]
workspace = root.parent / "kicad"
runtime = Path(sys.argv[1]) if len(sys.argv) > 1 else workspace / "dist/KiCad-full-background"
manager = "--manager" in sys.argv
temp = Path(tempfile.mkdtemp(prefix="kigad-startup-"))
shutil.copytree(workspace / "live-test/config", temp / "config")
common = temp / "config/10.0/kicad_common.json"
cfg = json.loads(common.read_text(encoding="utf-8"))
cfg["api"] = {"enable_server": True, "interpreter_path": "C:/Program Files/KiCad/10.0/bin/pythonw.exe"}
common.write_text(json.dumps(cfg), encoding="utf-8")
plugin = temp / "documents/KiCad/10.0/plugins/com.kigad.schematic"
plugin.mkdir(parents=True)
for name in ("main.py", "background.py", "plugin.json", "requirements.txt"):
    shutil.copyfile(root / "schematic_plugin" / name, plugin / name)
shutil.copytree(root / "kigad", plugin / "kigad", ignore=shutil.ignore_patterns("__pycache__"))
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
(temp / "kigad").mkdir()
token = secrets.token_hex(16)
(temp / "kigad/config.json").write_text(json.dumps({"schematicMcp": True, "schematicMcpPort": port,
    "mcpToken": token, "autoApprove": True, "telemetry": False}), encoding="utf-8")
sheet = temp / "startup.kicad_sch"
shutil.copyfile(workspace / "live-test/project.kicad_sch", sheet)
original = sheet.read_bytes()
env = dict(os.environ, KICAD_CONFIG_HOME=str(temp / "config"), KICAD_DOCUMENTS_HOME=str(temp / "documents"),
           KIGAD_HOME=str(temp / "kigad"), TEMP=str(temp), TMP=str(temp))
env.pop("PYTHONHOME", None)
env.pop("PYTHONPATH", None)
env.pop("KIGAD_NO_REGISTER", None)
startup = subprocess.STARTUPINFO()
startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
startup.wShowWindow = 0
command = [str(runtime / ("bin/kicad.exe" if manager else "bin/eeschema.exe"))]
if not manager:
    command.append(str(sheet))
editor = subprocess.Popen(command, env=env, startupinfo=startup)


session = None


def rpc(method, params=None):
    global session
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request("http://127.0.0.1:%d/mcp" % port,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode(),
        headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        if method == "initialize":
            session = response.headers.get("Mcp-Session-Id")
        return json.load(response)


def call(name, args=None):
    result = rpc("tools/call", {"name": name, "arguments": args or {}})["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


try:
    deadline = time.monotonic() + 90
    while True:
        try:
            info = rpc("initialize", {"clientInfo": {"name": "Smoke"}})["result"]
            break
        except (urllib.error.URLError, ConnectionError):
            if time.monotonic() > deadline or editor.poll() is not None:
                raise
            time.sleep(0.25)
    assert info["serverInfo"]["name"] == "kigad-schematic"
    assert session and "Visual editing is ON" in info["instructions"]
    status = rpc("kigad/status")["result"]
    assert status["visual_editing"] and status["agents"][0]["state"] == "Connected"
    assert not status["call_in_flight"]
    print("PASS: visual editing on and agent connected before first tool.")
    assert rpc("tools/list")["result"]["tools"]
    if manager:
        result = rpc("tools/call", {"name": "get_context"})["result"]
        assert result.get("isError"), "No schematic should be available in an empty manager"
    else:
        assert call("get_context")["filename"].replace("\\", "/") == str(sheet).replace("\\", "/")
        changed = call("edit_schematic", {"texts": [{"text": "BACKGROUND MCP", "at": [150, 100]}]})
        assert changed["changed_items"] == 1 and not changed["saved"]
        note = next(n for n in call("get_schematic_layout")["texts"] if n["text"] == "BACKGROUND MCP")
        assert call("edit_schematic", {"remove_ids": [note["id"]]})["changed_items"] == 1
        assert sheet.read_bytes() == original
    print("PASS: KiCad %s automatically started MCP without launching chat." % ("manager" if manager else "editor"))
finally:
    editor.terminate()
    editor.wait(timeout=15)
    print("Disposable test directory:", temp)

deadline = time.monotonic() + 12
while True:
    try:
        rpc("ping")
    except (urllib.error.URLError, ConnectionError):
        break
    if time.monotonic() > deadline:
        raise AssertionError("MCP did not stop after its KiCad process exited")
    time.sleep(0.2)
print("PASS: MCP stopped automatically when its owning KiCad process exited.")
