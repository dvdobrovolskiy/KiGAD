# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run with KiCad 10's Python. Exercises wx dispatch and an unsaved synthetic board."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["KIGAD_NO_REGISTER"] = "1"
os.environ["KIGAD_HOME"] = tempfile.mkdtemp(prefix="kigad-visual-")
import pcbnew
import wx
from kigad import activity_view, config, context, mcp, pcb_visual, ui

app = wx.App(False)
app.SetExitOnFrameDelete(False)
frame = wx.Frame(None)
board = pcbnew.BOARD()
replacement = pcbnew.BOARD()
switch_on_approval = threading.Event()
pcbnew.GetBoard = lambda: board
for ref in ("R1", "R2"):
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    board.Add(fp)
board.Add(pcbnew.NETINFO_ITEM(board, "GND"))
cfg = config.Config()
cfg.mcp, cfg.mcp_token, cfg.mcp_port = True, "local-test", 0
approvals, commits, failures, highlights = [], [], [], []


def commit(fn):
    assert wx.IsMainThread()
    commits.append(1)
    return fn()


def confirm(title, detail):
    assert wx.IsMainThread()
    if switch_on_approval.is_set():
        pcbnew.GetBoard = lambda: replacement
        return True
    approvals.append(title)
    return True


def inspect_highlights():
    if any(item.IsBrightened() for item in board.GetFootprints()):
        highlights.append(True)


# No editor frame exists in this test process.
pcbnew.Refresh = inspect_highlights
view = activity_view.ActivityView(frame, document=pcb_visual.identity)
activity_view._foreground = lambda pid: (-15000, -15000)
mcp.init(post=wx.CallAfter, document=view.identity, adapter=pcb_visual.execute,
         env_factory=lambda: dict(config=cfg, commit=commit, confirm=confirm))
mcp.apply(cfg)
cfg.mcp_port = mcp.port()


def run():
    def call(name, **args):
        reply = mcp.call_tool(name, args)
        assert not reply.get("isError"), reply
        return json.loads(reply["content"][0]["text"])
    try:
        assert call("list_footprints", limit=1)["next_offset"] == 1
        assert call("list_footprints", offset=1)["footprints"][0]["ref"] == "R2"
        assert len(call("get_footprint", refs=["R1", "R2"])) == 2
        items = [{"ref": "R1", "x": 20}, {"ref": "R2", "x": 40}]
        assert call("place_footprints", items=items)["placed"][1]["pos"][0] == 40
        assert len(commits) == 2 and len(approvals) == 1
        result = call("add_tracks", tracks=[dict(net="GND", points=[[20, 0], [25, 0], [30, 5]])],
                      vias=[dict(net="GND", at=[30, 5])])
        assert result["added"] == {"segments": 2, "vias": 1}
        assert len(commits) == 5 and len(approvals) == 2
        assert call("get_tracks")["count"] == 3
        assert call("delete_tracks", net="GND")["deleted"] == 3
        assert len(commits) == 8 and len(approvals) == 3
        assert mcp.call_tool("place_footprints", {"items": items * 25}).get("isError")
        assert len(commits) == 8 and len(approvals) == 3
        # A modal approval may outlive the board it described.
        switch_on_approval.set()
        blocked = mcp.call_tool("place_footprints", {"items": items})
        assert blocked.get("isError") and "Document changed" in blocked["content"][0]["text"]
        assert len(commits) == 8
        switch_on_approval.clear()
        restored = threading.Event()
        def restore():
            pcbnew.GetBoard = lambda: board
            view.identity()
            restored.set()
        wx.CallAfter(restore)
        assert restored.wait(2)
        assert call("delete_items", refs=["R2"])["deleted"] == 1
        cfg.visual_editing = False
        mcp.apply(cfg)
        call("place_footprints", items=[{"ref": "R1", "x": 12}, {"ref": "R1", "y": 17}])
        assert len(commits) == 10 and len(approvals) == 5
    except BaseException as exc:
        failures.append(exc)
    finally:
        wx.CallAfter(app.ExitMainLoop)


worker = threading.Thread(target=run, daemon=True)
wx.CallAfter(worker.start)
app.MainLoop()
mcp.stop()
if failures:
    raise failures[0]
assert highlights and not any(item.IsBrightened() for item in board.GetFootprints())
assert view.window and not view.window.IsActive()
if sys.platform == "win32":
    # Keep the test marker outside the desktop. Coordinates in motion are mm.
    calls = []
    def project(x, y):
        calls.append((x, y))
        return wx.Point(-15000, -15000)
    view.project = project
    row = dict(agent="A · 1", color="#5fcdff",
               motion=(view.current, time.monotonic() - .3, ((1, 2), (3, 4)), "Add Track  1/1"))
    view.draw_pointers([row])
    marker = view.pointers[row["color"]]
    assert calls[-1] == (3000000, 4000000) and marker.IsShown() and not marker.IsActive()
    view.project = lambda x, y: wx.Point(-2147483648, -2147483648)
    view.draw_pointers([row])
    assert not marker.IsShown()
    view.project = project
    view.draw_pointers([dict(row, motion=("other board", *row["motion"][1:]))])
    assert not marker.IsShown() and len(calls) == 1
    view.draw_pointers([row])
    view.draw_pointers([])
    assert not marker.IsShown()
assert context.fp_brief(context.find_footprint(board, "R1"))["pos"] == [12, 17]
settings = ui.SettingsDialog(None)
assert settings.visual.GetValue()
settings.Destroy()
frame.Destroy()
app.ProcessPendingEvents()
print("PASS PCB reads, wx badge, highlights, placements, tracks, via, deletes, limits, approvals and batch opt-out")
