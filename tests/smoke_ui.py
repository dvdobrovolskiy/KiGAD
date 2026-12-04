# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Offline test of the chat panel and the agent loop: a scripted fake model streams text, calls
tools on a real board and finishes; the panel is then saved as a PNG. No API key, no network.

    "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" tests\\smoke_ui.py <copy of project>.kicad_pcb [out.png]
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("KIGAD_HOME", os.path.join(HERE, "_home"))
os.environ["KIGAD_NO_REGISTER"] = "1"
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-offline-test")

import pcbnew   # noqa: E402
import wx       # noqa: E402

board = pcbnew.LoadBoard(sys.argv[1])
pcbnew.GetBoard = lambda: board

from kigad import ui   # noqa: E402

out_png = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "_out", "panel.png")
os.makedirs(os.path.dirname(out_png), exist_ok=True)

ANSWER_1 = "I'll look at the **GND** net and the layout first.\n"
ANSWER_2 = ("## Result\n\nThe board has `63` footprints on 2 layers.\n\n"
            "| Net | Pads | Status |\n|---|---|---|\n| GND | 40 | zone on B.Cu |\n| VCC | 12 | routed |\n\n"
            "Next steps:\n\n1. Check *decoupling* near U4\n2. Run DRC\n   - clearance\n   - unconnected\n\n"
            "```python\nfor fp in board.GetFootprints():\n    print(fp.GetReference())\n```\n"
            "See https://docs.kicad.org for details.")


class FakeClient:
    streams = True

    def __init__(self):
        self.calls = 0

    def create_message(self, system, messages, tools, on_text=None, on_thinking=None, cancel=None):
        self.calls += 1
        assert system[1].get("cache_control"), "snapshot block must carry the cache breakpoint"
        usage = {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 9000 * (self.calls - 1),
                 "cache_creation_input_tokens": 9000 if self.calls == 1 else 800}
        if self.calls == 1:
            on_thinking("Looking at the ground net and taking a screenshot of the board.")
            for i in range(0, len(ANSWER_1), 7):
                on_text(ANSWER_1[i:i + 7])
                time.sleep(0.01)
            return {"model": "claude-opus-5-5", "stop_reason": "tool_use", "usage": usage, "content": [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": ANSWER_1},
                {"type": "tool_use", "id": "t1", "name": "get_net", "input": {"name": "GND"}},
                {"type": "tool_use", "id": "t2", "name": "take_screenshot", "input": {}},
                {"type": "tool_use", "id": "t3", "name": "remember",
                 "input": {"scope": "board", "text": "Offline UI test board.", "category": "test"}}]}
        last = messages[-1]["content"]
        assert [b["type"] for b in last] == ["tool_result"] * 3, last
        assert isinstance(last[1]["content"], list) and last[1]["content"][0]["type"] == "image"
        for i in range(0, len(ANSWER_2), 9):
            on_text(ANSWER_2[i:i + 9])
            time.sleep(0.005)
        return {"model": "claude-opus-5-5", "stop_reason": "end_turn", "usage": usage,
                "content": [{"type": "text", "text": ANSWER_2}]}


app = wx.App(False)
frame = wx.Frame(None, title="KiGAD panel test", size=(560, 900))
panel = ui.ChatPanel(frame)
frame.Show()
agent = ui.get_agent()
agent.client = FakeClient()
ui.reload_config = lambda: agent.cfg           # keep the fake client across on_send()

state = {"phase": 0}


def step():
    if state["phase"] == 0:
        panel.input.SetValue("What is on this board? Check GND.")
        panel.on_send()
        state["phase"] = 1
    elif state["phase"] == 1 and not panel.busy and panel.current is None:
        state["phase"] = 2
        wx.CallLater(400, finish)
        return
    wx.CallLater(150, step)


def finish():
    frame.Raise()
    wx.SafeYield()
    rect = frame.GetScreenRect()            # a real screen capture: child controls included
    w, h = rect.width, rect.height
    bmp = wx.Bitmap(w, h)
    mem = wx.MemoryDC(bmp)
    mem.Blit(0, 0, w, h, wx.ScreenDC(), rect.x, rect.y)
    mem.SelectObject(wx.NullBitmap)
    bmp.ConvertToImage().SaveFile(out_png, wx.BITMAP_TYPE_PNG)
    print("api calls:", agent.client.calls)
    print("transcript roles:", [r for r, _t in panel.transcript])
    print("last line:", panel.transcript[-1][1].strip().split("\n")[-1])
    print("history messages:", [m["role"] for m in agent._states[ui.current_ref().key].history])
    print("saved", out_png)
    frame.Destroy()


wx.CallLater(300, step)
wx.CallLater(30000, lambda: (print("TIMEOUT"), frame.Destroy()))
app.MainLoop()
