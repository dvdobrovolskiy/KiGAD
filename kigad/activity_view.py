# SPDX-License-Identifier: AGPL-3.0-or-later
"""Passive, per-agent wx badges. Only the GUI timer touches native windows."""
import ctypes
from ctypes import wintypes
import os
import sys
import time

import wx

from . import mcp
from .mcp_activity import COLORS, EDIT


def _passive(window, key=0, flags=2):
    if sys.platform == "win32":
        api = ctypes.windll.user32
        hwnd = wintypes.HWND(window.GetHandle())
        style = api.GetWindowLongW(hwnd, -20)
        # WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT
        api.SetWindowLongW(hwnd, -20, style | 0x08080020)
        api.SetLayeredWindowAttributes(hwnd, key, 245, flags)


class Pointer(wx.Frame):
    """Small click-through desktop marker. It never adds an item to the board."""
    def __init__(self, owner, color):
        super().__init__(owner, title="KiGAD pointer",
                         style=wx.FRAME_NO_TASKBAR | wx.BORDER_NONE | wx.STAY_ON_TOP)
        self.color = color
        self.caption = ""
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetClientSize(self.FromDIP((118, 40)))
        self.Bind(wx.EVT_PAINT, self.paint)
        _passive(self, 0x010101, 3)

    def show_at(self, x, y, caption):
        if self.caption != caption:
            self.caption = caption
            self.Refresh()
        if tuple(self.GetPosition()) != (x, y):
            self.Move(x, y)
        if not self.IsShown():
            self.ShowWithoutActivating()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        px = self.FromDIP
        dc.SetBackground(wx.Brush("#010101"))
        dc.Clear()
        dc.SetBrush(wx.Brush(self.color))
        dc.SetPen(wx.Pen("#14202b", px(1)))
        dc.DrawPolygon([wx.Point(px(x), px(y)) for x,y in ((0,0),(18,7),(9,10),(6,18))])
        dc.SetBrush(wx.Brush("#14202b"))
        dc.SetPen(wx.Pen(self.color, px(1)))
        dc.DrawRoundedRectangle(px(13), px(12), px(103), px(25), px(5))
        dc.SetTextForeground(self.color)
        dc.SetFont(self.GetFont().Bold())
        text = self.caption
        while text and dc.GetTextExtent(text)[0] > px(94):
            text = text[:-1]
        dc.DrawText(text, px(18), px(16))


def _foreground(pid):
    if sys.platform != "win32":
        return None
    api = ctypes.windll.user32
    api.GetForegroundWindow.restype = wintypes.HWND
    hwnd = wintypes.HWND(api.GetForegroundWindow())
    owner = wintypes.DWORD()
    api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    rect = wintypes.RECT()
    if owner.value == pid and api.GetWindowRect(hwnd, ctypes.byref(rect)):
        return rect.left + 72, rect.top + 154


class ActivityView:
    def __init__(self, owner, pid=None, document=None):
        self.pid = pid or os.getpid()
        self.owner, self.window, self.rows = owner, None, []
        self.document = document
        self.pointers = {}
        self.project = None
        if document and sys.platform == "win32":
            self.project = getattr(sys.modules.get("pcbnew"), "GetBoardScreenPosition", None)
        self.current = document() if document else None
        self.timer = wx.Timer(owner)
        owner.Bind(wx.EVT_TIMER, self.refresh, self.timer)
        owner.Bind(wx.EVT_WINDOW_DESTROY, self.close)
        self.timer.Start(50)

    def close(self, event):
        if event.GetEventObject() is self.owner:
            self.timer.Stop()
            for pointer in self.pointers.values():
                pointer.Destroy()
            self.pointers.clear()
            if self.window:
                self.window.Destroy()
                self.window = None
        event.Skip()

    def identity(self):
        # The worker snapshots the last GUI observation at admission. Revalidate
        # against the live board UUID on the GUI thread before every step.
        if wx.IsMainThread():
            self.current = self.document()
        return self.current

    def refresh(self, event):
        if self.document and mcp.running():
            self.current = self.document()
        rows = mcp.activity.rows(self.current) if mcp.running() else []
        # Queue order changes every few milliseconds with several clients.
        # Keep each agent in its color slot while the other sessions advance.
        rows.sort(key=lambda r: COLORS.index(r["color"]))
        if self.document and self.current is None:
            rows = [r for r in rows if r["state"] == "Connected"]
        origin = _foreground(self.pid) if rows else None
        if self.project:
            self.draw_pointers(rows if origin else [])
        if not origin:
            if self.window and self.window.IsShown():
                self.window.Hide()
            return
        if not self.window:
            self.window = wx.Frame(self.owner, title="KiGAD activity",
                                   style=wx.FRAME_NO_TASKBAR | wx.BORDER_NONE | wx.STAY_ON_TOP)
            self.window.SetBackgroundStyle(wx.BG_STYLE_PAINT)
            self.window.Bind(wx.EVT_PAINT, self.paint)
            _passive(self.window)
        if rows != self.rows:
            self.rows = rows
            self.window.SetClientSize(self.window.FromDIP((310, 54 * len(rows))))
            self.window.Refresh()
        if tuple(self.window.GetPosition()) != origin:
            self.window.Move(origin)
        if not self.window.IsShown():
            self.window.ShowWithoutActivating()

    def draw_pointers(self, rows):
        now = time.monotonic()
        visible = set()
        for row in rows:
            if not row.get("motion"):
                continue
            doc, start, path, action = row["motion"]
            if doc is None or doc != self.current or now - start >= 1.2:
                continue
            t = min(1., (now - start) / EDIT)
            x, y = (round((a + t * (b-a)) * 1e6) for a,b in zip(path[0], path[-1]))
            pos = self.project(x, y)
            if pos.x == -2147483648 or pos.y == -2147483648:
                continue
            color = row["color"]
            if color not in self.pointers:
                self.pointers[color] = Pointer(self.owner, color)
            agent = row["agent"].split(" · ")[0]
            detail = action.rsplit("  ", 1)[0].removeprefix("Place ").removeprefix("Add ")
            self.pointers[color].show_at(pos.x, pos.y, f"{agent} · {detail}")
            visible.add(color)
        for color, pointer in self.pointers.items():
            if color not in visible and pointer.IsShown():
                pointer.Hide()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self.window)
        dc.SetBackground(wx.Brush("#18212e"))
        dc.Clear()
        px = self.window.FromDIP
        font = self.window.GetFont()
        for i, row in enumerate(self.rows):
            y, color = i * 54, row["color"]
            dc.SetPen(wx.Pen(color, px(2)))
            dc.SetBrush(wx.Brush(color))
            dc.DrawLine(px(2), px(y+2), px(2), px(y+51))
            dc.SetTextForeground(color)
            dc.SetFont(font.Bold())
            dc.DrawText(row["agent"] + "   " + row["state"], px(11), px(y+4))
            dc.SetFont(font)
            dc.SetTextForeground("#edf1f7")
            dc.DrawText(row["action"][:34], px(11), px(y+26))
            path = row.get("path")
            if path:
                dc.SetPen(wx.Pen("#8a9bad"))
                dc.SetBrush(wx.TRANSPARENT_BRUSH)
                dc.DrawRectangle(px(251), px(y+8), px(53), px(37))
                dc.SetPen(wx.Pen(color, px(2)))
                dc.SetBrush(wx.Brush(color))
                w, h = row.get("extent", (0, 0))
                x0, y0 = (0, 0) if w and h else path[0]
                scale = min(45/w, 29/h) if w and h else 14/max(1, *(abs(v-b) for p in path for v,b in zip(p,(x0,y0))))
                points = [(px(int((255 if w else 277)+(x-x0)*scale)),
                           px(int(y+(12 if h else 26)+(yy-y0)*scale))) for x, yy in path]
                dc.SetClippingRegion(px(252), px(y+9), px(51), px(35))
                if len(points) > 1:
                    dc.DrawLines(points)
                dc.DrawCircle(*points[-1], px(3))
                dc.DestroyClippingRegion()
