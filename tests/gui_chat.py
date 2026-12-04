# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Runs INSIDE the PCB editor (KIGAD_SELFTEST=<this file>, see plugin._selftest): opens the docked
chat and plays one turn with a scripted fake model that reads the board, looks at it (the picture
also appears in the chat), changes a value in the schematic files, syncs the board from the
schematic and routes a track (undoable edits made from the worker thread through the GUI bridge),
then answers. No API calls."""
import base64
import json
import os
import traceback

import pcbnew
import wx

from kigad import plugin, tools, ui

OUT = os.environ.get("KIGAD_SELFTEST_OUT") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
R = {}


def save():
    with open(os.path.join(OUT, "chat.json"), "w", encoding="utf-8") as f:
        json.dump(R, f, indent=1, default=str)


ANSWER = ("Done.\n\n| Step | Result |\n|---|---|\n| Read GND | 40 pads |\n| Routed | 2 segments on **F.Cu** |\n\n"
          "- one undo step in the editor\n- `Ctrl+Z` takes it back")


class FakeClient:
    streams = True
    calls = 0

    def create_message(self, system, messages, tools_, on_text=None, on_thinking=None, cancel=None):
        FakeClient.calls += 1
        usage = {"input_tokens": 900, "output_tokens": 200, "cache_read_input_tokens": 15000 * (FakeClient.calls - 1),
                 "cache_creation_input_tokens": 15000 if FakeClient.calls == 1 else 400}
        if FakeClient.calls == 1:
            on_thinking("Reading the ground net, then routing a short test track.")
            on_text("Let me check the net and route it.\n")
            return {"model": "claude-opus-5-5", "stop_reason": "tool_use", "usage": usage, "content": [
                {"type": "text", "text": "Let me check the net and route it.\n"},
                {"type": "tool_use", "id": "a", "name": "get_net", "input": {"name": "GND"}},
                {"type": "tool_use", "id": "c", "name": "take_screenshot", "input": {"refs": ["U4", "L1"]}},
                {"type": "tool_use", "id": "d", "name": "edit_schematic",
                 "input": {"set": [{"ref": "R1", "value": "11K", "fields": {"MPN": "TEST-11K"}}]}},
                {"type": "tool_use", "id": "e", "name": "sync_from_schematic", "input": {}},
                {"type": "tool_use", "id": "b", "name": "add_tracks",
                 "input": {"tracks": [{"net": "GND", "layer": "F.Cu", "points": [[20, 20], [30, 20], [35, 25]]}]}}]}
        R["tool_results"] = [str(b.get("content"))[:160] for b in messages[-1]["content"]]
        on_text(ANSWER)
        return {"model": "claude-opus-5-5", "stop_reason": "end_turn", "usage": usage,
                "content": [{"type": "text", "text": ANSWER}]}


try:
    panel = ui.show_chat()
    agent = ui.get_agent()
    agent.client = FakeClient()
    agent.cfg.anthropic_key = agent.cfg.anthropic_key or "sk-ant-offline"
    ui.reload_config = lambda: agent.cfg
    ui._session_auto_approve = True
    R["tracks_before"] = len(list(pcbnew.GetBoard().GetTracks()))
    panel.input.SetValue("Check GND and route a test track.")
    panel.on_send()
except Exception:
    R["error"] = traceback.format_exc()
save()


def poll():
    try:
        if panel.busy or panel.current is not None:
            wx.CallLater(300, poll)
            return
        R["tracks_after"] = len(list(pcbnew.GetBoard().GetTracks()))
        R["r1_value_on_board"] = pcbnew.GetBoard().FindFootprintByReference("R1").GetValue()
        R["undo_available"] = plugin.committer.undo_available
        R["transcript"] = [(r, t[-220:]) for r, t in panel.transcript]
        R["title"] = ui.pcb_frame().GetTitle()
        blocks = tools.execute("take_screenshot", {"source": "editor"}, {})
        with open(os.path.join(OUT, "chat.png"), "wb") as f:
            f.write(base64.b64decode(blocks[0]["source"]["data"]))
    except Exception:
        R["error"] = traceback.format_exc()
    R["done"] = True
    save()


wx.CallLater(1200, poll)
