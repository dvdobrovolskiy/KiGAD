# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""KiCad entry point: the action plugin behind the toolbar button (Tools > External Plugins > KiGAD),
and the trick that turns the assistant's board edits into normal undo steps."""
import os
import traceback

import pcbnew
import wx

from . import log

PLUGIN_NAME = "KiGAD - AI assistant"
_RES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources")


class Committer:
    """Runs a board edit so that KiCad records it as ONE undo step and marks the board modified.

    The scripting API has no "commit" call: KiCad snapshots the board only around ActionPlugin.Run(),
    i.e. when the user picks the plugin from the menu. The chat panel edits the board long after
    Run() has returned, so those edits would bypass undo. Instead of editing directly, we hand the
    edit to our own plugin and fire the plugin's menu command: KiCad then calls Run() - which
    executes the pending edit - inside its usual snapshot / diff / undo bookkeeping.
    If the menu entry cannot be found (or KiCad did not call back), the edit is applied directly:
    it works, but without an undo step.
    """

    def __init__(self):
        self.pending = None
        self.result = None
        self.error = None
        self.done = False
        self.undo_available = None      # None = not tried yet

    def _menu_id(self, frame):
        bar = frame.GetMenuBar() if frame is not None else None
        if bar is None:
            return None

        def walk(menu):
            for item in menu.GetMenuItems():
                sub = item.GetSubMenu()
                if sub is not None:
                    found = walk(sub)
                    if found is not None:
                        return found
                elif item.GetItemLabelText() == PLUGIN_NAME:
                    return item.GetId()
            return None

        for i in range(bar.GetMenuCount()):
            found = walk(bar.GetMenu(i))
            if found is not None:
                return found
        return None

    def run(self, fn):
        """Execute fn() (GUI thread) as an undoable edit; returns its result or raises its error."""
        if self.pending is not None or pcbnew.IsActionRunning():
            return fn()                                   # already inside a commit
        from . import ui
        frame = ui.pcb_frame()
        menu_id = self._menu_id(frame) if self.undo_available is not False else None
        if menu_id is None:
            return fn()
        self.pending, self.done, self.error, self.result = fn, False, None, None
        try:
            event = wx.CommandEvent(wx.wxEVT_MENU, menu_id)
            event.SetEventObject(frame)
            frame.ProcessWindowEvent(event)               # KiCad -> KiGADPlugin.Run() -> execute()
        except Exception:
            log.write("commit through the plugin menu failed:\n" + traceback.format_exc(limit=6))
        if not self.done:                                 # KiCad never called Run(): fall back for good
            self.pending = None
            self.undo_available = False
            log.write("KiCad did not run the plugin from its menu id; edits are applied without undo steps.")
            return fn()
        self.undo_available = True
        if self.error is not None:
            raise self.error
        return self.result

    def execute(self):
        """Called from KiGADPlugin.Run() while KiCad is recording an undo step."""
        fn, self.pending = self.pending, None
        try:
            self.result = fn()
        except Exception as ex:
            self.error = ex
        self.done = True


committer = Committer()


class KiGADPlugin(pcbnew.ActionPlugin):
    def defaults(self):
        self.name = PLUGIN_NAME
        self.category = "AI"
        self.description = ("Chat with an AI model (Claude or any OpenAI-compatible API) that sees this board and its "
                            "schematic and can design it: placement, routing, zones, DRC.")
        self.show_toolbar_button = True
        self.icon_file_name = os.path.join(_RES, "kigad.png")
        self.dark_icon_file_name = os.path.join(_RES, "kigad_dark.png")

    def Run(self):
        if committer.pending is not None:
            committer.execute()
            return
        try:
            from . import ui
            ui._committer = committer
            ui.show_chat()
        except Exception:
            text = traceback.format_exc()
            log.write("could not open the chat:\n" + text)
            wx.MessageBox("KiGAD could not open its panel:\n\n" + text[-1500:], "KiGAD", wx.OK | wx.ICON_ERROR)


def _selftest():
    """Developer hook: KIGAD_SELFTEST=<script.py> runs that script inside the PCB editor a few seconds
    after start-up (used to test the parts that only exist in the real GUI)."""
    path = os.environ.get("KIGAD_SELFTEST")
    if not path or not os.path.isfile(path):
        return

    def go():
        try:
            from . import ui
            ui._committer = committer
            with open(path, "r", encoding="utf-8") as f:
                code = f.read()
            exec(compile(code, path, "exec"), {"__name__": "__kigad_selftest__", "__file__": path})
        except Exception:
            log.write("selftest failed:\n" + traceback.format_exc())

    wx.CallLater(int(os.environ.get("KIGAD_SELFTEST_DELAY_MS") or 6000), go)


def _start_mcp():
    """Local MCP server for Claude Code, if enabled in Settings (needs the GUI thread and the wx app)."""
    try:
        from . import config, family_telemetry, ui
        cfg = config.Config.load()
        family_telemetry.session(cfg)
        if cfg.mcp:
            ui._committer = ui._committer or committer
            ui.apply_mcp(cfg)
    except Exception:
        log.write("MCP server did not start:\n" + traceback.format_exc(limit=6))


try:
    _selftest()
    if not os.environ.get("KIGAD_NO_REGISTER"):
        wx.CallLater(3000, _start_mcp)
except Exception:
    pass
