# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Headless test of the MCP server on a real board, and of the Settings / Claude Code dialogs:

    "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" tests\\smoke_mcp.py <copy of project>.kicad_pcb

Starts the server on a spare port with the real tool executors (confirmations auto-approved, no undo
runner outside the editor), drives it over HTTP like Claude Code would (initialize, tools/list, get_context,
list_footprints, take_screenshot, remember / forget, save_board to a scratch file), then builds the dialogs
in a wx.App. No API key, no network beyond 127.0.0.1."""
import json
import os
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("KIGAD_HOME", os.path.join(HERE, "_home"))
os.environ["KIGAD_NO_REGISTER"] = "1"

import pcbnew   # noqa: E402
import wx       # noqa: E402

board = pcbnew.LoadBoard(sys.argv[1])
pcbnew.GetBoard = lambda: board

from kigad import config, mcp, memory, project, ui   # noqa: E402

PORT = 17715
checks = []


def check(name, cond, detail=""):
    checks.append((name, bool(cond)))
    print(("ok   " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail and not cond else ""))


cfg = config.Config.load()
confirmations = []


def env_factory():
    ref = project.of(board)
    return {"user_mem": memory.Memory.load_user(), "board_mem": memory.Memory.load_board(ref), "config": cfg,
            "confirm": lambda t, x: confirmations.append(t) or True, "commit": None}


mcp.init(None, env_factory)
check("server starts", mcp.start(PORT, cfg.mcp_token), mcp.last_error())
URL = "http://127.0.0.1:%d/mcp" % PORT


def rpc(method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + cfg.mcp_token)
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def call(name, args=None):
    return rpc("tools/call", {"name": name, "arguments": args or {}})["result"]


r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
check("initialize", r["result"]["serverInfo"]["name"] == "KiGAD")
names = [t["name"] for t in rpc("tools/list")["result"]["tools"]]
check("tools listed", "run_python" in names and "save_board" in names and "get_context" in names, names)
r = call("get_context")
check("get_context", not r.get("isError") and "footprints" in r["content"][0]["text"].lower(), r["content"][0]["text"][:200])
r = call("list_footprints", {"limit": 5})
check("list_footprints", not r.get("isError") and r["content"][0]["text"].strip(), r["content"][0]["text"][:200])
r = call("take_screenshot", {})
imgs = [c for c in r["content"] if c["type"] == "image"]
check("take_screenshot -> MCP image part", not r.get("isError") and imgs and imgs[0]["mimeType"] == "image/png"
      and len(imgs[0]["data"]) > 1000, r["content"][0] if r.get("isError") else "")
r = call("remember", {"scope": "user", "text": "smoke_mcp note - delete me"})
check("remember", "Saved to user memory" in r["content"][0]["text"], r["content"][0]["text"])
nid = r["content"][0]["text"].split("[")[-1].rstrip("].")
r = call("forget", {"scope": "user", "id": nid})
check("forget", "Forgot" in r["content"][0]["text"] and not memory.Memory.load_user().entries, r["content"][0]["text"])
out = os.path.join(tempfile.mkdtemp(prefix="kigad_mcp_"), "saved.kicad_pcb")
r = call("save_board", {"path": out})
check("save_board confirms and writes", "Saved" in r["content"][0]["text"] and os.path.getsize(out) > 1000
      and confirmations[-1] == "Save the board", r["content"][0]["text"])
r = call("save_board", {"path": out + ".txt"})
check("save_board refuses a bad extension", r.get("isError"))
r = rpc("tools/call", {"name": "bogus_tool", "arguments": {}})
check("unknown tool rejected", r.get("error", {}).get("code") == -32602, r)
mcp.stop()
check("server stops", not mcp.running())

app = wx.App(False)
try:
    d = ui.SettingsDialog(None)
    d.provider.SetSelection(1)
    d.on_provider()
    d._set_key("sk-not-a-real-key")
    d.provider.SetSelection(0)
    d.on_provider()
    d.provider.SetSelection(1)
    d.on_provider()
    check("settings dialog builds; typed key kept across a provider switch", d._key() == "sk-not-a-real-key")
    check("settings dialog: price row enabled for OpenAI-compatible", d.price_in.IsEnabled() and not d.workspace.IsEnabled())
    d.Destroy()
    m = ui.McpDialog(None)
    check("Claude Code dialog builds with the registration command", m.cmd.GetValue().startswith("claude mcp add --transport http kigad"))
    m.Destroy()
except Exception as ex:
    import traceback
    check("dialogs build", False, traceback.format_exc())

failed = [n for n, ok in checks if not ok]
print("\n%d checks, %d failed%s" % (len(checks), len(failed), (": " + ", ".join(failed)) if failed else ""))
sys.exit(1 if failed else 0)
