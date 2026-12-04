"""Local end-to-end check on a disposable sheet; no user files or LLM calls.

Run with the prepared KiCad tools Python. Launches and closes its own hidden editor.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["KIGAD_NO_REGISTER"] = "1"
os.environ["KIGAD_KICAD_VERSION"] = "10.0"
import pynng
from kigad import mcp, schematic_mcp
from kigad.schematic_ipc import SchematicIPC
from kigad.schematic_tools import Backend
from kigad.ipc_proto.common import envelope_pb2 as envelope
from kigad.ipc_proto.schematic import schematic_commands_pb2 as messages
from types import SimpleNamespace

workspace = ROOT.parent / "kicad"
temp = Path(tempfile.mkdtemp(prefix="kigad-mcp-live-"))
shutil.copytree(workspace / "live-test/config", temp / "config")
sheet = temp / "mcp-smoke.kicad_sch"
shutil.copyfile(workspace / "live-test/project.kicad_sch", sheet)
original = sheet.read_bytes()
env = dict(os.environ, KICAD_CONFIG_HOME=str(temp / "config"), TEMP=str(temp), TMP=str(temp))
env.pop("PYTHONHOME", None)
env.pop("PYTHONPATH", None)
os.environ["KICAD_CONFIG_HOME"] = str(temp / "config")
os.environ["KIGAD_HOME"] = str(temp / "kigad")
startup = subprocess.STARTUPINFO()
startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
startup.wShowWindow = 0
editor = subprocess.Popen([str(workspace / "dist/KiCad-full/bin/eeschema.exe"), str(sheet)],
                          env=env, startupinfo=startup)
ipc = None
try:
    address = "ipc://" + str(temp / "kicad/api.sock")
    deadline = time.monotonic() + 45
    while True:
        try:
            with pynng.Req0(send_timeout=500, recv_timeout=500, resend_time=-1) as probe:
                probe.dial(address, block=False)
                request = envelope.ApiRequest()
                request.header.client_name = "kigad-mcp-smoke"
                request.message.Pack(messages.GetSheetSnapshot())
                probe.send(request.SerializeToString())
                response = envelope.ApiResponse.FromString(probe.recv())
                if response.status.status != envelope.AS_OK:
                    raise RuntimeError(response.status.error_message)
                ipc = SchematicIPC(address, response.header.kicad_token)
                break
        except Exception:
            if time.monotonic() > deadline or editor.poll() is not None:
                raise
            time.sleep(0.2)
    backend = Backend(ipc)
    assert Path(backend.filename).resolve() == sheet.resolve()
    schematic_mcp.attach(backend, lambda: {"config": SimpleNamespace(auto_approve=False),
                                         "confirm": lambda *args: True})
    assert mcp.start(0, "disposable-smoke-token"), mcp.last_error()

    def call(name, args=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args or {}}}
        req = urllib.request.Request(mcp.url(), data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer disposable-smoke-token"})
        with urllib.request.urlopen(req, timeout=40) as reply:
            response = json.load(reply)
        assert "error" not in response, response
        result = response["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    before = call("get_context")
    assert call("get_symbol", {"symbol": "Device:R"})
    added = call("edit_schematic", {"texts": [{"text": "MCP LIVE CHECK", "at": [150, 100]}]})
    assert added["changed_items"] == 1 and added["saved"] is False
    after = call("get_schematic_layout")
    notes = [note for note in after["texts"] if note.get("text") == "MCP LIVE CHECK"]
    assert len(notes) == 1, after["texts"]
    removed = call("edit_schematic", {"remove_ids": [notes[0]["id"]]})
    assert removed["changed_items"] == 1
    assert call("get_schematic_layout")["texts"] == before["texts"]
    assert sheet.read_bytes() == original, "The editor saved unexpectedly"
    print("PASS: packaged KiCad -> live IPC -> authenticated HTTP MCP read/add/remove; file unchanged.")
finally:
    mcp.stop()
    if ipc:
        ipc.close()
    # This process owns only the disposable editor launched above.
    editor.terminate()
    editor.wait(timeout=15)
    print("Disposable check directory:", temp)
