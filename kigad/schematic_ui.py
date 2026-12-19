# SPDX-License-Identifier: AGPL-3.0-or-later
"""Standalone IPC plugin window; the editor owns document data and undo history."""
import threading
import wx

from . import client, config, mcp, schematic_mcp
from .agent import Agent


class SchematicWindow(wx.Frame):
    def __init__(self, backend, service=None):
        super().__init__(None, title="KiGAD — " + backend.ref.title, size=(680, 760))
        self.backend = backend
        self.service = service
        self.agent = Agent(config.Config.load(), backend=backend)
        self.running = False
        panel = wx.Panel(self)
        layout = wx.BoxSizer(wx.VERTICAL)
        self.chat = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2)
        self.chat.SetValue("Connected to the live schematic. Changes use native Ctrl+Z; save in KiCad.\n")
        if self.agent.cfg.telemetry:
            self.chat.AppendText("Anonymous usage and error statistics are on. You can turn them off in Settings.\n")
        layout.Add(self.chat, 1, wx.EXPAND | wx.ALL, 8)
        self.input = wx.TextCtrl(panel, style=wx.TE_MULTILINE)
        self.input.SetHint("Ask about this sheet or describe a change…")
        layout.Add(self.input, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.send = wx.Button(panel, label="Send")
        stop = wx.Button(panel, label="Stop")
        self.settings = wx.Button(panel, label="Settings")
        self.reset = wx.Button(panel, label="New conversation")
        self.mcp_button = wx.Button(panel, label="MCP connection")
        self.reconnect = wx.Button(panel, label="Reconnect sheet")
        for button in (self.send, stop, self.settings, self.reset, self.mcp_button, self.reconnect):
            buttons.Add(button, 0, wx.ALL, 4)
        layout.Add(buttons, 0, wx.ALL, 4)
        panel.SetSizer(layout)
        self.CreateStatusBar()
        self.send.Bind(wx.EVT_BUTTON, self.on_send)
        stop.Bind(wx.EVT_BUTTON, lambda event: self.agent.stop())
        self.reset.Bind(wx.EVT_BUTTON, self.on_reset)
        self.settings.Bind(wx.EVT_BUTTON, self.on_settings)
        self.mcp_button.Bind(wx.EVT_BUTTON, self.on_mcp)
        self.reconnect.Bind(wx.EVT_BUTTON, self.on_reconnect)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        if self.service is None:
            from .activity_view import ActivityView
            self.activity = ActivityView(self, document=mcp.current_document)
            schematic_mcp.attach(self.backend, lambda: {"config": self.agent.cfg, "confirm": self.confirm})
        self.apply_mcp()

    def apply_mcp(self):
        if self.service is not None:
            self.service.cfg = self.agent.cfg
        cfg = schematic_mcp.settings(self.agent.cfg)
        mcp.apply(cfg)
        self.SetStatusText("Schematic MCP: " + mcp.status_text(cfg))

    def on_mcp(self, event):
        cfg = schematic_mcp.settings(self.agent.cfg)
        dialog = wx.Dialog(self, title="KiGAD Schematic MCP", size=(700, 260))
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(wx.StaticText(dialog, label="Schematic MCP: " + mcp.status_text(cfg)), 0, wx.ALL, 8)
        layout.Add(wx.StaticText(dialog, label="MCP runs in the background while KiCad is open. Closing chat keeps it running."), 0, wx.ALL, 8)
        layout.Add(wx.StaticText(dialog, label="Use %s with mcpToken from config.json. Claude Code example:" % mcp.url(cfg)), 0, wx.ALL, 8)
        command = wx.TextCtrl(dialog, value=mcp.register_command(cfg), style=wx.TE_MULTILINE | wx.TE_READONLY)
        layout.Add(command, 1, wx.EXPAND | wx.ALL, 8)
        copy = wx.Button(dialog, label="Copy connection command")
        def copy_command(event):
            if wx.TheClipboard.Open():
                try:
                    wx.TheClipboard.SetData(wx.TextDataObject(command.GetValue()))
                finally:
                    wx.TheClipboard.Close()
        copy.Bind(wx.EVT_BUTTON, copy_command)
        layout.Add(copy, 0, wx.ALL, 8)
        dialog.SetSizer(layout)
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def on_reconnect(self, event):
        mcp.chat_busy = True
        if self.running or mcp.call_in_flight():
            mcp.chat_busy = self.running
            self.SetStatusText("Wait for the active chat or MCP call before reconnecting.")
            return
        mcp.chat_busy = True
        try:
            self.backend.reconnect()
            self.agent.reset(self.backend.ref)
            self.SetTitle("KiGAD — " + self.backend.ref.title)
            self.chat.SetValue("Connected to the displayed sheet. New conversation.\n")
        except Exception as error:
            self.SetStatusText(str(error))
        finally:
            mcp.chat_busy = False

    def on_reset(self, event):
        if self.running or mcp.call_in_flight():
            return
        self.agent.reset(self.backend.ref)
        self.chat.SetValue("New conversation. The next message reads the live schematic.\n")

    def on_settings(self, event):
        mcp.chat_busy = True
        if self.running or mcp.call_in_flight():
            mcp.chat_busy = self.running
            self.SetStatusText("Wait for the active chat or MCP call before changing settings.")
            return
        mcp.chat_busy = True
        cfg = self.agent.cfg
        dialog = wx.Dialog(self, title="KiGAD settings", size=(540, 540))
        layout = wx.BoxSizer(wx.VERTICAL)
        provider = wx.Choice(dialog, choices=["Anthropic", "OpenAI-compatible"])
        provider.SetSelection(1 if cfg.is_openai else 0)
        model = wx.TextCtrl(dialog, value=cfg.model)
        url = wx.TextCtrl(dialog, value=cfg.openai_base_url)
        key = wx.TextCtrl(dialog, style=wx.TE_PASSWORD)
        def switch_provider(event):
            key.Clear()
            model.SetValue(cfg.openai_model if provider.GetSelection() else cfg.anthropic_model)
        provider.Bind(wx.EVT_CHOICE, switch_provider)

        def check(testing):
            selected = config.PROVIDER_OPENAI if provider.GetSelection() else config.PROVIDER_ANTHROPIC
            root = config.normalize_base_url(url.GetValue())
            if provider.GetSelection():
                problem = client.provider_checks.endpoint_problem(root)
                if problem:
                    wx.MessageBox(problem, "API settings", wx.OK | wx.ICON_WARNING, dialog)
                    return False
            changed = provider.GetSelection() and root != cfg.openai_base_url
            typed = config.clean_key(key.GetValue())
            active = typed or cfg.key_for(selected)[0]
            if not testing and (not active or not (typed or changed or selected != cfg.provider or model.GetValue().strip() != cfg.model)):
                return True
            if active and changed and not typed and wx.MessageBox(
                    "Send the stored key to the changed API root?\n" + root, "API settings",
                    wx.YES_NO | wx.NO_DEFAULT, dialog) != wx.YES:
                return False
            ok, msg = client.verify_api_key(active, selected, root, model=model.GetValue().strip(),
                                            workspace_id=cfg.workspace_id)
            if testing:
                wx.MessageBox(msg, "Model check", wx.OK | (wx.ICON_INFORMATION if ok else wx.ICON_WARNING), dialog)
                return ok
            return ok or wx.MessageBox(msg + "\n\nSave unverified settings?", "Model check",
                                       wx.YES_NO | wx.NO_DEFAULT, dialog) == wx.YES
        for label, field in [("Provider", provider), ("Model", model),
                             ("OpenAI-compatible base URL", url), ("New API key (blank keeps stored key)", key)]:
            layout.Add(wx.StaticText(dialog, label=label), 0, wx.LEFT | wx.TOP, 8)
            layout.Add(field, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        enabled = wx.CheckBox(dialog, label="Local schematic MCP server")
        enabled.SetValue(cfg.schematic_mcp)
        port = wx.SpinCtrl(dialog, min=1024, max=65535, initial=cfg.schematic_mcp_port)
        auto = wx.CheckBox(dialog, label="Auto-approve edits (chat and schematic MCP)")
        auto.SetValue(cfg.auto_approve)
        layout.Add(enabled, 0, wx.ALL, 8)
        visual = wx.CheckBox(dialog, label="Visual editing — follow MCP inspections and edits")
        visual.SetValue(cfg.visual_editing)
        layout.Add(visual, 0, wx.ALL, 8)
        layout.Add(wx.StaticText(dialog, label="Schematic MCP port (PCB uses 7713)"), 0, wx.LEFT, 8)
        layout.Add(port, 0, wx.LEFT, 8)
        telemetry = wx.CheckBox(dialog, label="Collect anonymous usage data")
        telemetry.SetValue(cfg.telemetry)
        layout.Add(telemetry, 0, wx.ALL, 8)
        layout.Add(auto, 0, wx.ALL, 8)
        test = wx.Button(dialog, label="Test provider and model")
        test.Bind(wx.EVT_BUTTON, lambda event: check(True))
        layout.Add(test, 0, wx.LEFT, 8)
        layout.Add(dialog.CreateButtonSizer(wx.OK | wx.CANCEL), 0, wx.ALL | wx.ALIGN_RIGHT, 8)
        dialog.SetSizer(layout)
        dialog.SetMinSize(dialog.ClientToWindowSize(layout.GetMinSize()))
        dialog.Fit()
        try:
            while dialog.ShowModal() == wx.ID_OK:
                if not check(False):
                    continue
                selected = config.PROVIDER_OPENAI if provider.GetSelection() else config.PROVIDER_ANTHROPIC
                config.save_settings(provider=selected,
                                     model=model.GetValue().strip() if selected == config.PROVIDER_ANTHROPIC else None,
                                     openai_model=model.GetValue().strip() if selected == config.PROVIDER_OPENAI else None,
                                     openai_base_url=url.GetValue(),
                                     schematic_mcp=enabled.GetValue(), schematic_mcp_port=port.GetValue(),
                                     visual_editing=visual.GetValue(),
                                     auto_approve=auto.GetValue(), telemetry=telemetry.GetValue())
                if key.GetValue().strip():
                    config.save_api_key(key.GetValue(), provider=selected, base_url=url.GetValue())
                self.agent.set_config(config.Config.load())
                self.agent.reset(self.backend.ref)
                self.apply_mcp()
                break
        finally:
            dialog.Destroy()
            mcp.chat_busy = False

    def confirm(self, title, text):
        done = threading.Event()
        answer = [False]

        def ask():
            try:
                answer[0] = wx.MessageBox(text, title, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
                                          self) == wx.YES
            finally:
                done.set()

        wx.CallAfter(ask)
        done.wait()
        return answer[0] and (not self.running or not self.agent.cancel.is_set())

    def on_send(self, event):
        text = self.input.GetValue().strip()
        if not text or self.running:
            return
        # Set busy before checking in-flight calls so no new MCP call can start.
        mcp.chat_busy = True
        if mcp.call_in_flight():
            mcp.chat_busy = False
            self.SetStatusText("An MCP call is active; wait for it to finish.")
            return
        self.input.Clear()
        self.chat.AppendText("\nYou: " + text + "\n\n")
        self.running = True
        for button in (self.send, self.reset, self.settings, self.reconnect):
            button.Disable()

        def run():
            try:
                self.agent.ask(self.backend.ref, text,
                               lambda value: wx.CallAfter(self.chat.AppendText, value),
                               lambda value: wx.CallAfter(self.SetStatusText, value),
                               lambda function: function(), self.confirm)
            except Exception as error:
                wx.CallAfter(self.chat.AppendText, "\nError: " + str(error) + "\n")
            finally:
                wx.CallAfter(self.finished)

        threading.Thread(target=run, daemon=True).start()

    def finished(self):
        self.running = False
        mcp.chat_busy = False
        for button in (self.send, self.reset, self.settings, self.reconnect):
            button.Enable()
        self.SetStatusText("Ready · Schematic MCP: " + mcp.status_text(schematic_mcp.settings(self.agent.cfg)))

    def on_close(self, event):
        if self.service is not None:
            self.Hide()
            return
        mcp.chat_busy = True
        if self.running or mcp.call_in_flight():
            self.agent.stop()
            self.SetStatusText("Stopping; close again after the request finishes.")
            if not self.running:
                mcp.chat_busy = False
            event.Veto()
            return
        mcp.stop()
        self.backend.ipc.close()
        self.Destroy()


def main():
    from .schematic_service import main as run_service
    run_service()
