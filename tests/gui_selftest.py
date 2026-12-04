# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Runs INSIDE the PCB editor (see plugin._selftest) and checks what only exists there:

    set KIGAD_SELFTEST=<this file>
    set KIGAD_SELFTEST_OUT=<folder for result.json / editor.png>
    set KIGAD_HOME=<scratch folder>          (keeps the test away from the real config)
    pcbnew.exe <copy of a project>.kicad_pcb

Checks: the plugin's menu entry and toolbar registration, opening the chat panel (docked), board
edits as undo steps (edit -> Undo -> gone -> Redo -> back), in-process DRC, the editor capture.
"""
import json
import os
import traceback

import pcbnew
import wx

from kigad import config, context, memory, plugin, project, tools, ui

OUT = os.environ.get("KIGAD_SELFTEST_OUT") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
R = {"kicad": pcbnew.Version(), "steps": []}


def step(name, fn):
    try:
        R["steps"].append({"step": name, "ok": True, "result": fn()})
    except Exception:
        R["steps"].append({"step": name, "ok": False, "error": traceback.format_exc(limit=5)})
    with open(os.path.join(OUT, "result.json"), "w", encoding="utf-8") as f:
        json.dump(R, f, indent=1, default=str)


def menu_command(frame, wx_id):
    ev = wx.CommandEvent(wx.wxEVT_MENU, wx_id)
    ev.SetEventObject(frame)
    return frame.ProcessWindowEvent(ev)


def find_menu(frame, label):
    bar = frame.GetMenuBar()

    def walk(menu):
        for item in menu.GetMenuItems():
            sub = item.GetSubMenu()
            if sub is not None:
                found = walk(sub)
                if found is not None:
                    return found
            elif item.GetItemLabelText().split("\t")[0] == label:
                return item.GetId()
        return None

    for i in range(bar.GetMenuCount()):
        found = walk(bar.GetMenu(i))
        if found is not None:
            return found
    return None


frame = ui.pcb_frame()
board = pcbnew.GetBoard()
ref = project.of(board)
env = {"config": config.Config.load(), "confirm": None, "commit": plugin.committer.run,
       "user_mem": memory.Memory.load_user(), "board_mem": memory.Memory.load_board(ref)}


def n_tracks():
    return len(list(pcbnew.GetBoard().GetTracks()))


step("frame", lambda: {"name": frame.GetName(), "title": frame.GetTitle(), "board": ref.path,
                       "top_level_windows": [(w.GetName(), w.GetTitle()) for w in wx.GetTopLevelWindows()]})
step("plugin_menu_id", lambda: plugin.committer._menu_id(frame))
step("open_chat", lambda: (ui.show_chat(), {"panel": type(ui._panel).__name__, "floating": bool(ui._float),
                                             "pane_ok": ui._aui_manager(frame).GetPane(ui.PANE_NAME).IsOk(),
                                             "pane_shown": ui._aui_manager(frame).GetPane(ui.PANE_NAME).IsShown(),
                                             "panel_size": tuple(ui._panel.GetSize())})[1])

before = n_tracks()
net = sorted(context.net_pads(board).items(), key=lambda kv: -len(kv[1]))[0][0]
step("add_tracks_commit", lambda: {
    "result": tools.execute("add_tracks", {"tracks": [{"net": net, "layer": "F.Cu", "points": [[20, 20], [30, 20], [35, 25]]}]}, env)[:200],
    "tracks": "%d -> %d" % (before, n_tracks()), "undo_available": plugin.committer.undo_available})
step("undo", lambda: (menu_command(frame, wx.ID_UNDO), "tracks after undo: %d (was %d before the edit)" % (n_tracks(), before))[1])
step("redo", lambda: (menu_command(frame, wx.ID_REDO), "tracks after redo: %d" % n_tracks())[1])
step("undo_again", lambda: (menu_command(frame, wx.ID_UNDO), "tracks after undo: %d" % n_tracks())[1])
step("run_python_commit", lambda: tools.execute("run_python", {
    "purpose": "selftest: add and delete a track",
    "code": "t = add_track('%s', 'B.Cu', [(40, 40), (50, 40)])\nboard.Delete(t[0])\nlen(board.GetTracks())" % net}, env)[:300])
step("modified_flag", lambda: {"title": frame.GetTitle()})
step("drc_in_process", lambda: tools.execute("run_drc", {"limit": 3}, env)[:700])
step("footprint_libs", lambda: {"gui_nicknames": len(list(pcbnew.GetFootprintLibraries())),
                                "table": len(tools.libs.table(ref.dir))})
step("selection", lambda: tools.execute("get_selection", {}, env)[:200])
step("focus", lambda: tools.execute("focus", {"ref": context.footprints_sorted(board)[0].GetReference()}, env))


def capture():
    blocks = tools.execute("take_screenshot", {"source": "editor"}, env)
    import base64
    with open(os.path.join(OUT, "editor.png"), "wb") as f:
        f.write(base64.b64decode(blocks[0]["source"]["data"]))
    return "saved"


def finish():
    step("capture_editor", capture)
    R["done"] = True
    step("end", lambda: "ok")


wx.CallLater(1500, finish)
