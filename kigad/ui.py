# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""wxPython UI: chat panel (docked in the PCB editor or floating), settings dialog (provider, API key,
model, ...), MCP connection dialog, memory dialog, confirmation dialog. Same layout and behaviour as FreeGAD's panel."""
import base64
import io
import os
import threading
import traceback
import webbrowser
from html import escape as html_escape

import pcbnew
import wx
import wx.aui
import wx.html

from . import __version__ as VERSION
from . import agent as agent_mod
from . import client as llm
from . import config as config_mod
from . import history as history_mod
from . import log, markdown, metrics, project
from . import mcp as mcp_mod

PANE_NAME = "KiGADChat"
MAX_SAVED_IMAGES = 150
_IMAGE_CAPTIONS = {"view_schematic": "schematic", "take_screenshot": "board"}


def images_dir():
    """Pictures shown in the chat (what the tools rendered for the model) are kept here."""
    return os.path.join(config_mod.app_dir(), "images")


def save_chat_image(b64_png):
    d = images_dir()
    os.makedirs(d, exist_ok=True)
    import time
    path = os.path.join(d, "%d.png" % int(time.time() * 1000))
    with open(path, "wb") as f:
        f.write(base64.b64decode(b64_png))
    try:
        files = sorted(os.path.join(d, n) for n in os.listdir(d) if n.endswith(".png"))
        for old in files[:-MAX_SAVED_IMAGES]:
            os.remove(old)
    except Exception:
        pass
    return path

_panel = None           # the ChatPanel, wherever it lives
_float = None           # the floating frame, when not docked
_agent = None
_committer = None       # set by plugin.py: runs board edits as one undo step


def get_agent():
    global _agent
    if _agent is None:
        _agent = agent_mod.Agent(config_mod.Config.load())
    return _agent


def reload_config():
    cfg = config_mod.Config.load()
    get_agent().set_config(cfg)
    return cfg


def pcb_frame():
    """The PCB editor's top-level window (None outside KiCad)."""
    for w in wx.GetTopLevelWindows():
        try:
            if w.GetName() == "PcbFrame":
                return w
        except Exception:
            pass
    for w in wx.GetTopLevelWindows():
        try:
            if "PCB Editor" in w.GetTitle():
                return w
        except Exception:
            pass
    return None


def current_ref():
    return project.of(pcbnew.GetBoard())


def _alive(win):
    try:
        return bool(win)
    except Exception:
        return False


def _ask(parent, text, title="KiGAD"):
    return wx.MessageBox(text, title, wx.YES_NO | wx.ICON_QUESTION, parent) == wx.YES


# ------------------------------------------------------------------ GUI-thread bridge

class MainBridge:
    """Lets the worker thread run a callable on the GUI thread and wait for its result."""

    def call(self, fn):
        if wx.IsMainThread():
            return fn()
        box = {}
        done = threading.Event()

        def run():
            try:
                box["result"] = fn()
            except Exception as ex:
                box["error"] = ex
            finally:
                done.set()

        wx.CallAfter(run)
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")


# ------------------------------------------------------------------ dialogs

class SettingsDialog(wx.Dialog):
    """Everything in one place: provider, its API key (tested against the API, stored encrypted), model,
    base URL, price, effort, limits, panel options, MCP server. Keys are kept per provider, so switching
    the provider later is just a setting."""

    KEY_LINKS = {
        config_mod.PROVIDER_ANTHROPIC:
            '<font size="-1">Get a key at <a href="https://console.anthropic.com/settings/keys">console.anthropic.com</a></font>',
        config_mod.PROVIDER_OPENAI:
            '<font size="-1">Get a key at <a href="https://platform.openai.com/api-keys">platform.openai.com</a>, '
            '<a href="https://openrouter.ai/keys">openrouter.ai</a> or the service behind the base URL</font>',
    }

    def __init__(self, parent=None):
        super().__init__(parent, title="KiGAD - Settings", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        cfg = config_mod.Config.load()
        self.cfg = cfg
        self._models = {config_mod.PROVIDER_ANTHROPIC: cfg.anthropic_model, config_mod.PROVIDER_OPENAI: cfg.openai_model}
        self._keys = {}            # provider -> key typed in this dialog ("" = keep the stored one)
        self._current = None
        self._switching = False
        outer = wx.BoxSizer(wx.VERTICAL)
        form = wx.FlexGridSizer(0, 2, 6, 10)
        form.AddGrowableCol(1, 1)

        def row(label, ctrl):
            form.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            form.Add(ctrl, 1, wx.EXPAND)

        self.provider = wx.Choice(self, choices=["Anthropic (Claude)", "OpenAI-compatible (OpenAI, OpenRouter, DeepSeek, local, …)"])
        self.provider.SetSelection(1 if cfg.is_openai else 0)
        row("Provider", self.provider)

        # API key of the provider shown above: tested with the Test button, saved encrypted with the dialog.
        # wx cannot switch TE_PASSWORD at run time, so "Show" swaps two text controls.
        key_row = wx.BoxSizer(wx.HORIZONTAL)
        self.edit = wx.TextCtrl(self, style=wx.TE_PASSWORD)
        self.edit_plain = wx.TextCtrl(self)
        self.edit_plain.Hide()
        key_row.Add(self.edit, 1, wx.ALIGN_CENTER_VERTICAL)
        key_row.Add(self.edit_plain, 1, wx.ALIGN_CENTER_VERTICAL)
        self.show_cb = wx.CheckBox(self, label="Show")
        self.show_cb.Bind(wx.EVT_CHECKBOX, self.on_show)
        key_row.Add(self.show_cb, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
        self.test_btn = wx.Button(self, label="Test", style=wx.BU_EXACTFIT)
        self.test_btn.SetToolTip("Check provider, API root and advertised model support without generating a response")
        self.test_btn.Bind(wx.EVT_BUTTON, self.on_test)
        key_row.Add(self.test_btn, 0, wx.LEFT, 6)
        self.remove_btn = wx.Button(self, label="Remove", style=wx.BU_EXACTFIT)
        self.remove_btn.SetToolTip("Delete the stored key of this provider from config.json")
        self.remove_btn.Bind(wx.EVT_BUTTON, self.on_remove)
        key_row.Add(self.remove_btn, 0, wx.LEFT, 4)
        row("API key", key_row)
        for e in (self.edit, self.edit_plain):
            e.Bind(wx.EVT_TEXT, lambda _e: None if self._switching else self.key_msg.SetLabel(""))
        self.key_status = wx.StaticText(self, label="")
        row("", self.key_status)
        self.link = wx.html.HtmlWindow(self, size=(-1, 22), style=wx.html.HW_SCROLLBAR_NEVER | wx.BORDER_NONE)
        self.link.SetBackgroundColour(self.GetBackgroundColour())
        self.link.Bind(wx.html.EVT_HTML_LINK_CLICKED, lambda e: webbrowser.open(e.GetLinkInfo().GetHref()))
        row("", self.link)
        self.key_msg = wx.StaticText(self, label="")
        row("", self.key_msg)

        self.ws_label = wx.StaticText(self, label="Workspace ID")
        self.workspace = wx.TextCtrl(self, value=cfg.workspace_id)
        self.workspace.SetHint("empty for a key made for one workspace - otherwise wrkspc_…")
        self.workspace.SetToolTip("Only for Anthropic keys that work in several workspaces (personal and service-account "
                                  "keys not scoped to one): the ID from Claude Console > Settings > Workspaces. "
                                  "It is sent with every request as the anthropic-workspace-id header.")
        form.Add(self.ws_label, 0, wx.ALIGN_CENTER_VERTICAL)
        form.Add(self.workspace, 1, wx.EXPAND)

        self.model = wx.ComboBox(self)
        row("Model", self.model)

        self.base_url = wx.ComboBox(self, value=cfg.openai_base_url, choices=config_mod.KNOWN_BASE_URLS)
        # The URL only applies to OpenAI-compatible servers, so typing or picking one selects that provider.
        self.base_url.Bind(wx.EVT_TEXT, lambda _e: None if self._switching else self._select_openai())
        self.base_url.Bind(wx.EVT_COMBOBOX, lambda _e: self._select_openai())
        row("Base URL", self.base_url)

        # Price of the model in the Model box, USD per 1M tokens, for models the built-in table does not know
        # (OpenAI-compatible only; OpenRouter reports the real cost itself and wins over this).
        self._prices = dict(cfg.openai_prices)      # working copy: lower-case model id -> ModelPrice
        self._priced_model = None                   # model id the price boxes currently show
        self._price_dirty = False                   # the user typed in a price box since it was loaded
        price_row = wx.BoxSizer(wx.HORIZONTAL)
        tip = ("List price of the model typed above, in US dollars per million tokens: input, output and cached input "
               "(prompt-cache hits; leave empty to charge them as input). Used only to show the money spent under each "
               "answer. Known OpenAI and Anthropic models need no entry; OpenRouter reports the real cost itself.")
        self.price_in, self.price_out, self.price_cached = (wx.TextCtrl(self, size=(64, -1), style=wx.TE_RIGHT) for _ in range(3))
        self.price_units = []
        for unit, box in (("in", self.price_in), ("out", self.price_out), ("cached", self.price_cached)):
            lbl = wx.StaticText(self, label=unit)
            self.price_units.append(lbl)
            box.SetToolTip(tip)
            box.Bind(wx.EVT_TEXT, lambda _e: None if self._switching else self._mark_price_dirty())
            price_row.Add(lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
            price_row.Add(box, 0, wx.RIGHT, 10)
        self.price_label = wx.StaticText(self, label="Price, $ per 1M tokens")
        self.price_label.SetToolTip(tip)
        form.Add(self.price_label, 0, wx.ALIGN_CENTER_VERTICAL)
        form.Add(price_row, 1, wx.EXPAND)
        self.model.Bind(wx.EVT_TEXT, lambda _e: None if self._switching else self._show_price_for(self.model.GetValue()))
        self.model.Bind(wx.EVT_COMBOBOX, lambda _e: None if self._switching else self._show_price_for(self.model.GetValue()))

        effort_row = wx.BoxSizer(wx.HORIZONTAL)
        self.effort = wx.Choice(self, choices=config_mod.EFFORTS)
        self.effort.SetStringSelection(cfg.effort)
        self.effort.SetToolTip("How hard the model thinks (and how much it costs).")
        effort_row.Add(self.effort, 0, wx.ALIGN_CENTER_VERTICAL)
        self.effort_hint = wx.StaticText(self, label="")
        effort_row.Add(self.effort_hint, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 10)
        form.Add(wx.StaticText(self, label="Effort"), 0, wx.ALIGN_CENTER_VERTICAL)
        form.Add(effort_row, 1, wx.EXPAND)

        self.max_tokens = wx.SpinCtrl(self, min=1024, max=128000, initial=cfg.max_tokens)
        self.max_tokens.SetToolTip("Upper limit for one model response (thinking included).")
        row("Max output tokens", self.max_tokens)

        self.cache_ttl = wx.Choice(self, choices=["5 minutes (cheapest writes)", "1 hour (for slow, thoughtful sessions)"])
        self.cache_ttl.SetSelection(1 if cfg.cache_ttl == "1h" else 0)
        self.cache_ttl.SetToolTip("Anthropic prompt cache: the conversation so far is re-read at a fraction of the input "
                                  "price while the cache is alive. 5 minutes is refreshed by every request; pick 1 hour "
                                  "(cache writes cost 2x instead of 1.25x) if you usually pause longer between messages.")
        row("Prompt cache lifetime", self.cache_ttl)

        self.script_timeout = wx.SpinCtrl(self, min=0, max=3600, initial=cfg.script_timeout)
        self.script_timeout.SetToolTip("A run_python script running longer than this many seconds is aborted (the editor "
                                       "is blocked while it runs). 0 = never abort.")
        row("Script time limit, s", self.script_timeout)
        outer.Add(form, 0, wx.EXPAND | wx.ALL, 10)

        self.fallbacks = wx.CheckBox(self, label="Server-side refusal fallback to another model (Anthropic only)")
        self.fallbacks.SetValue(cfg.fallbacks)
        self.thinking = wx.CheckBox(self, label="Show what the model is thinking in the status line (Anthropic)")
        self.thinking.SetValue(cfg.show_thinking)
        self.auto = wx.CheckBox(self, label="Auto-approve edits (no confirmation dialogs)")
        self.auto.SetValue(cfg.auto_approve)
        self.telemetry = wx.CheckBox(self, label="Collect anonymous usage data")
        self.telemetry.SetValue(cfg.telemetry)
        self.dock = wx.CheckBox(self, label="Dock the chat inside the PCB editor window (applies when reopened)")
        self.dock.SetValue(cfg.dock_panel)
        self.mcp = wx.CheckBox(self, label="Local MCP server (%s)" % mcp_mod.url(cfg))
        self.mcp.SetValue(cfg.mcp)
        self.mcp.SetToolTip("Use the local URL and mcpToken from config.json with your MCP client.")
        self.visual = wx.CheckBox(self, label="Visual editing — follow MCP inspections and edits one object at a time")
        self.visual.SetValue(cfg.visual_editing)
        self.visual.SetToolTip("Placement, routing and deletion steps can require separate Undos.")
        for cb in (self.fallbacks, self.thinking, self.auto, self.dock, self.mcp, self.visual, self.telemetry):
            outer.Add(cb, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        spent = metrics.spend_summary()
        info = wx.StaticText(self, label="Config file: " + config_mod.file_path() +
                             "\nKeys are stored there encrypted for this Windows user (one per provider); "
                             "ANTHROPIC_API_KEY / OPENAI_API_KEY from the environment are used when nothing is stored." +
                             ("\nSpent with KiGAD: " + spent + " (estimate from list prices)." if spent else ""))
        outer.Add(info, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        bb = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        self.FindWindowById(wx.ID_OK, self).SetLabel("Save")
        outer.Add(bb, 0, wx.EXPAND | wx.ALL, 10)
        self.Bind(wx.EVT_BUTTON, self.on_ok, id=wx.ID_OK)
        self.provider.Bind(wx.EVT_CHOICE, lambda e: self.on_provider())
        self.SetSizer(outer)
        self.on_provider()
        self.SetMinSize((640, -1))
        self.Fit()
        self.CentreOnParent()

    # -- helpers
    def _prov(self):
        return config_mod.PROVIDER_OPENAI if self.provider.GetSelection() == 1 else config_mod.PROVIDER_ANTHROPIC

    def _select_openai(self):
        if self.provider.GetSelection() != 1:
            self.provider.SetSelection(1)
            self.on_provider()

    def _base_url(self):
        return config_mod.normalize_base_url(self.base_url.GetValue())

    def _key_ctrl(self):
        return self.edit_plain if self.show_cb.GetValue() else self.edit

    def _key(self):
        return config_mod.clean_key(self._key_ctrl().GetValue())

    def _set_key(self, text):
        for e in (self.edit, self.edit_plain):
            e.ChangeValue(text or "")

    def _workspace(self):
        return config_mod.clean_key(self.workspace.GetValue())

    def _say(self, text):
        self.key_msg.SetLabel(text)
        self.key_msg.Wrap(max(self.GetClientSize().width - 180, 300))
        self.Layout()
        self.Fit()

    def on_show(self, _e):
        on = self.show_cb.GetValue()
        src, dst = (self.edit, self.edit_plain) if on else (self.edit_plain, self.edit)
        dst.ChangeValue(src.GetValue())
        src.Hide()
        dst.Show()
        self.Layout()

    def _mark_price_dirty(self):
        self._price_dirty = True

    @staticmethod
    def _parse_price(t):
        t = (t or "").strip().replace(",", ".").lstrip("$")
        try:
            v = float(t)
        except ValueError:
            return 0.0
        return v if v > 0 else 0.0

    @staticmethod
    def _format_price(v):
        return ("%.4f" % v).rstrip("0").rstrip(".") if v > 0 else ""

    def _commit_price(self):
        """Store what the price boxes show (if the user edited them) under the model they were shown for."""
        if not self._price_dirty or not (self._priced_model or "").strip():
            return
        self._price_dirty = False
        key = self._priced_model.strip().lower()
        p = config_mod.ModelPrice(self._parse_price(self.price_in.GetValue()), self._parse_price(self.price_out.GetValue()),
                                  self._parse_price(self.price_cached.GetValue()))
        if p.inp > 0 or p.out > 0:
            self._prices[key] = p
        else:
            self._prices.pop(key, None)

    def _show_price_for(self, model):
        """Commit the previous model's price, then load the boxes for the given model id (None = clear)."""
        self._commit_price()
        self._priced_model = model
        p = None
        mid = (model or "").strip().lower()
        if mid:
            p = self._prices.get(mid)
            if p is None and "/" in mid:     # "vendor/model" entered after the price was saved without the vendor
                p = self._prices.get(mid.split("/", 1)[1])
        was = self._switching
        self._switching = True
        try:
            self.price_in.ChangeValue(self._format_price(p.inp if p else 0))
            self.price_out.ChangeValue(self._format_price(p.out if p else 0))
            self.price_cached.ChangeValue(self._format_price(p.cached if p else 0))
        finally:
            self._switching = was
        self._price_dirty = False

    def on_provider(self):
        if self._switching:
            return
        self._switching = True
        try:
            self._on_provider()
        finally:
            self._switching = False

    def _on_provider(self):
        if self._current:
            self._models[self._current] = self.model.GetValue().strip()
            self._keys[self._current] = self._key()
        p = self._prov()
        self._current = p
        openai = p == config_mod.PROVIDER_OPENAI
        self.model.Set(config_mod.KNOWN_OPENAI_MODELS if openai else config_mod.KNOWN_MODELS)
        self.model.ChangeValue(self._models.get(p) or
                               (config_mod.DEFAULT_OPENAI_MODEL if openai else config_mod.DEFAULT_MODEL))
        # prices are kept per OpenAI-compatible model id; under Anthropic the row is greyed out and empty
        self.price_label.Enable(openai)
        for w in (self.price_in, self.price_out, self.price_cached, *self.price_units):
            w.Enable(openai)
        self._show_price_for(self.model.GetValue() if openai else None)
        # the base URL stays editable under Anthropic: editing it switches the provider (see __init__)
        self.fallbacks.Enable(not openai)
        self.cache_ttl.Enable(not openai)
        self.thinking.Enable(not openai)
        self.ws_label.Enable(not openai)
        self.workspace.Enable(not openai)
        self.effort_hint.SetLabel("sent as reasoning_effort (low / medium / high)" if openai else "low = fast … max = deepest")
        self._set_key(self._keys.get(p, ""))
        for e in (self.edit, self.edit_plain):
            e.SetHint("sk-… (the key of the service behind the base URL)" if openai else "sk-ant-…")
        self.link.SetPage(self.KEY_LINKS[p])
        self.key_msg.SetLabel("")             # a verdict about the other provider would be misleading
        self._refresh_key_status()

    def _refresh_key_status(self):
        p = self._prov()
        key, src = self.cfg.key_for(p)
        env = "OPENAI_API_KEY" if p == config_mod.PROVIDER_OPENAI else "ANTHROPIC_API_KEY"
        if key and src == "config":
            txt, color = "Key: saved (encrypted). Paste a new one above to replace it.", wx.Colour(100, 180, 100)
        elif key and src == "env":
            txt, color = "Key: from %s in the environment. A key saved here takes priority." % env, wx.Colour(200, 170, 60)
        else:
            txt, color = "No key for this provider yet - paste it above and Save.", wx.Colour(220, 140, 60)
        self.key_status.SetLabel(txt)
        self.key_status.SetForegroundColour(color)
        self.remove_btn.Enable(bool(key) and src == "config")

    def _selected_model(self, provider):
        return self.model.GetValue().strip() or (config_mod.DEFAULT_OPENAI_MODEL if provider == config_mod.PROVIDER_OPENAI else config_mod.DEFAULT_MODEL)

    def _confirm_destination(self, provider):
        if provider != config_mod.PROVIDER_OPENAI or self._base_url() == self.cfg.openai_base_url:
            return True
        message = "Send the stored API key to the changed endpoint?\n" + self._base_url()
        return _ask(self, message)

    def _effective_key(self, p):
        """The key the dialog would use for a provider: typed here, else the stored / environment one."""
        typed = self._key() if p == self._current else (self._keys.get(p) or "")
        return typed or (self.cfg.key_for(p)[0] or "")

    def _verify(self, key, provider):
        """Check a key; when Anthropic wants a workspace and the key may list them, fill it in."""
        openai = provider == config_mod.PROVIDER_OPENAI
        base = self._base_url() if openai else None
        ws = "" if openai else self._workspace()
        ok, m = llm.verify_api_key(key, provider, base, model=self._selected_model(provider), workspace_id=ws)
        if not ok and m == llm.WORKSPACE_HINT:
            found = llm.list_workspaces(key)
            if len(found) == 1:
                self.workspace.SetValue(found[0][0])
            elif len(found) > 1:
                with wx.SingleChoiceDialog(self, "This key works in several workspaces. Which one should KiGAD use?",
                                           "KiGAD - workspace", ["%s  (%s)" % (n or "unnamed", i) for i, n in found]) as dlg:
                    if dlg.ShowModal() == wx.ID_OK:
                        self.workspace.SetValue(found[dlg.GetSelection()][0])
            if found and self._workspace():
                ok, m = llm.verify_api_key(key, provider, base, model=self._selected_model(provider), workspace_id=self._workspace())
        return ok, m

    # -- actions
    def on_test(self, _e=None):
        p = self._prov()
        k = self._effective_key(p)
        which = "The key you entered" if self._key() else "The stored key"
        if not k:
            self._say("Enter a key first.")
            return
        if p == config_mod.PROVIDER_OPENAI and not self._base_url().startswith("http"):
            self._say("Enter the base URL of the API first, e.g. https://api.openai.com/v1 or https://openrouter.ai/api/v1.")
            return
        if not self._key() and not self._confirm_destination(p): return
        self._say("Checking…")
        wx.SafeYield(self, True)
        ok, m = self._verify(k, p)
        self._say(m if ok else ("✖ %s: %s" % (which, m)))

    def on_remove(self, _e=None):
        p = self._prov()
        if not _ask(self, "Delete the stored %s API key from %s?" % (p, config_mod.file_path())):
            return
        config_mod.clear_api_key(p)
        self.cfg = config_mod.Config.load()
        self._keys[p] = ""
        self._set_key("")
        self._say("Stored key removed.")
        self._refresh_key_status()
        reload_config()

    def on_ok(self, _e=None):
        p = self._prov()
        openai = p == config_mod.PROVIDER_OPENAI
        if openai:
            self._commit_price()
        self._models[p] = self.model.GetValue().strip()
        self._keys[p] = self._key()
        base = self._base_url()
        if openai and not base.startswith("http"):
            wx.MessageBox("Enter the base URL of the API, e.g. https://api.openai.com/v1 or https://openrouter.ai/api/v1.",
                          "KiGAD", wx.OK | wx.ICON_WARNING, self)
            return
        typed = {prov: k for prov, k in self._keys.items() if k}
        model = self._selected_model(p)
        self._models[p] = model
        if openai:
            problem = llm.provider_checks.endpoint_problem(base)
            if problem:
                wx.MessageBox(problem, "KiGAD", wx.OK | wx.ICON_WARNING, self)
                return
        changed = (p in typed or p != self.cfg.provider or model != self.cfg.model or
                   (openai and base != self.cfg.openai_base_url) or
                   (not openai and self._workspace() != self.cfg.workspace_id))
        active = self._effective_key(p)
        if active and changed:
            if p not in typed and not self._confirm_destination(p):
                return
            ok, message = self._verify(active, p)
            if not ok:
                message += "\n\nSave these unverified settings anyway?"
                if not (_ask(self, message)):
                    return
        for prov, k in typed.items():
            if prov == config_mod.PROVIDER_ANTHROPIC and not config_mod.looks_like_anthropic_key(k):
                if not _ask(self, "The Anthropic key doesn't look like one (sk-ant-…). Save it anyway?"):
                    return
            try:
                config_mod.save_api_key(k, prov, base_url=base if prov == config_mod.PROVIDER_OPENAI else None,
                                        keep_provider=True)
            except Exception as ex:
                wx.MessageBox("Could not save the key:\n" + str(ex), "KiGAD", wx.OK | wx.ICON_ERROR, self)
                return
        try:
            config_mod.save_workspace_id(self._workspace())
            config_mod.save_settings(provider=p,
                                     model=self._models[config_mod.PROVIDER_ANTHROPIC] or config_mod.DEFAULT_MODEL,
                                     openai_model=self._models[config_mod.PROVIDER_OPENAI] or config_mod.DEFAULT_OPENAI_MODEL,
                                     openai_base_url=base or config_mod.DEFAULT_OPENAI_BASE_URL,
                                     effort=self.effort.GetStringSelection() or config_mod.DEFAULT_EFFORT,
                                     max_tokens=self.max_tokens.GetValue(),
                                     fallbacks=self.fallbacks.GetValue(),
                                     auto_approve=self.auto.GetValue(),
                                     telemetry=self.telemetry.GetValue(),
                                     cache_ttl="1h" if self.cache_ttl.GetSelection() == 1 else "5m",
                                     show_thinking=self.thinking.GetValue(),
                                     script_timeout=self.script_timeout.GetValue(),
                                     dock_panel=self.dock.GetValue(),
                                     openai_prices=self._prices,
                                     mcp=self.mcp.GetValue(), visual_editing=self.visual.GetValue())
        except Exception as ex:
            wx.MessageBox("Could not save settings:\n" + str(ex), "KiGAD", wx.OK | wx.ICON_ERROR, self)
            return
        cfg = reload_config()
        if _alive(_panel):
            _panel.sync_from_config()
            _panel.show_welcome()
        apply_mcp(cfg)
        if cfg.mcp and not mcp_mod.running():
            wx.MessageBox("The MCP server did not start: %s" % mcp_mod.last_error(), "KiGAD", wx.OK | wx.ICON_WARNING, self)
        if not cfg.has_api_key:
            wx.MessageBox("Settings saved, but there is no %s API key yet - KiGAD cannot answer until you enter one here."
                          % cfg.provider_label, "KiGAD", wx.OK | wx.ICON_INFORMATION, self)
        self.EndModal(wx.ID_OK)


_activity_view = None


def apply_mcp(cfg):
    """Start / stop the local MCP server to match the settings (GUI thread; the server hops back here per call)."""
    try:
        global _activity_view
        if cfg.mcp and (_activity_view is None or not _alive(_activity_view.owner)):
            from .activity_view import ActivityView
            from . import pcb_visual
            frame = pcb_frame()
            if frame is None:
                raise RuntimeError("PCB editor window unavailable")
            _activity_view = ActivityView(frame, document=pcb_visual.identity)
            mcp_mod.init(post=wx.CallAfter, document=_activity_view.identity, adapter=pcb_visual.execute)
        mcp_mod.apply(cfg)
    except Exception:
        log.write("MCP server: " + traceback.format_exc(limit=6))


class McpDialog(wx.Dialog):
    """Status of the local MCP server and the one-line command that registers it in Claude Code."""

    def __init__(self, parent=None):
        super().__init__(parent, title="KiGAD - MCP connection", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        cfg = config_mod.Config.load()
        cmd = mcp_mod.register_command(cfg)
        lay = wx.BoxSizer(wx.VERTICAL)
        self.status = wx.StaticText(self, label="MCP server: " + mcp_mod.status_text(cfg))
        self.status.SetFont(self.status.GetFont().Bold())
        lay.Add(self.status, 0, wx.ALL, 10)
        lay.Add(wx.StaticText(self, label="Use %s with mcpToken from config.json. Claude Code example:" % mcp_mod.url(cfg)), 0, wx.LEFT | wx.RIGHT, 10)
        self.cmd = wx.TextCtrl(self, value=cmd, style=wx.TE_READONLY)
        self.cmd.SetFont(wx.Font(wx.FontInfo(9).Family(wx.FONTFAMILY_TELETYPE)))
        lay.Add(self.cmd, 0, wx.EXPAND | wx.ALL, 10)
        note = wx.StaticText(self, label=(
            "Then in Claude Code, /mcp shows 'kigad' connected; its tools work on the board open in the PCB editor "
            "(edits still ask for confirmation here unless auto-approve is on). Remove with: claude mcp remove kigad. "
            "The server listens on 127.0.0.1 only; mcpPort in config.json changes the port."))
        note.Wrap(620)
        lay.Add(note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        btns = wx.BoxSizer(wx.HORIZONTAL)
        copy = wx.Button(self, label="Copy command")
        copy.Bind(wx.EVT_BUTTON, self.on_copy)
        settings = wx.Button(self, label="Settings…")
        settings.Bind(wx.EVT_BUTTON, self.on_settings)
        close = wx.Button(self, wx.ID_CANCEL, "Close")
        for b in (copy, settings, close):
            btns.Add(b, 0, wx.RIGHT, 6)
        lay.Add(btns, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.copied = wx.StaticText(self, label="")
        lay.Add(self.copied, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.SetSizer(lay)
        self.SetMinSize((660, -1))
        self.Fit()
        self.CentreOnParent()

    def on_copy(self, _e=None):
        try:
            if wx.TheClipboard.Open():
                try:
                    wx.TheClipboard.SetData(wx.TextDataObject(self.cmd.GetValue()))
                finally:
                    wx.TheClipboard.Close()
                self.copied.SetLabel("Copied to the clipboard.")
        except Exception:
            self.copied.SetLabel("")

    def on_settings(self, _e=None):
        with SettingsDialog(self) as dlg:
            dlg.ShowModal()
        self.EndModal(wx.ID_OK)


class MemoryDialog(wx.Dialog):
    def __init__(self, parent=None):
        super().__init__(parent, title="KiGAD - Memory", size=(820, 480),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.ref = current_ref()
        self.user_mem, self.board_mem = get_agent().memories(self.ref)

        lay = wx.BoxSizer(wx.VERTICAL)
        self.list = wx.ListCtrl(self, style=wx.LC_REPORT)
        for i, (name, width) in enumerate((("Scope", 150), ("Id", 70), ("Category", 90), ("Note", 380), ("Created", 90))):
            self.list.InsertColumn(i, name, width=width)
        lay.Add(self.list, 1, wx.EXPAND | wx.ALL, 8)

        btns = wx.BoxSizer(wx.HORIZONTAL)
        del_btn = wx.Button(self, label="Delete selected")
        clear_user = wx.Button(self, label="Clear user memory")
        clear_board = wx.Button(self, label="Clear board memory")
        clear_hist = wx.Button(self, label="Clear chat history")
        clear_hist.SetToolTip("Delete the saved transcript for this board (" + history_mod.history_dir() + ")")
        close = wx.Button(self, wx.ID_CANCEL, "Close")
        for b in (del_btn, clear_user, clear_board, clear_hist, close):
            btns.Add(b, 0, wx.RIGHT, 6)
        lay.Add(btns, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        del_btn.Bind(wx.EVT_BUTTON, self.on_delete)
        clear_user.Bind(wx.EVT_BUTTON, lambda e: self.on_clear(self.user_mem))
        clear_board.Bind(wx.EVT_BUTTON, lambda e: self.on_clear(self.board_mem))
        clear_hist.Bind(wx.EVT_BUTTON, self.on_clear_history)
        self.SetSizer(lay)
        self.refresh()
        self.CentreOnParent()

    def refresh(self):
        self.list.DeleteAllItems()
        self.rows = []
        for m in (self.board_mem, self.user_mem):
            if m is None:
                continue
            for e in m.entries:
                i = self.list.InsertItem(self.list.GetItemCount(), f"{m.scope} ({m.title})")
                for col, text in enumerate((e.id, e.category or "", e.text, e.created[:10]), start=1):
                    self.list.SetItem(i, col, text)
                self.rows.append((m, e.id))

    def on_delete(self, _e):
        i = self.list.GetFirstSelected()
        victims = []
        while i != -1:
            victims.append(self.rows[i])
            i = self.list.GetNextSelected(i)
        for m, entry_id in victims:
            m.remove(entry_id)
        self._after_change()

    def on_clear(self, m):
        if m is None:
            return
        if _ask(self, f"Clear all {m.scope} memory?"):
            m.clear()
            self._after_change()

    def on_clear_history(self, _e):
        if _ask(self, "Delete the saved chat history for this board?"):
            if _alive(_panel):
                _panel.clear_history()
            else:
                history_mod.History(self.ref).clear()
            get_agent().reset(self.ref)

    def _after_change(self):
        get_agent().reset(self.ref)   # next turn rebuilds the system prompt from the edited stores
        self.refresh()


_session_auto_approve = False


def confirm_dialog(title, text):
    global _session_auto_approve
    if _session_auto_approve:
        return True
    parent = pcb_frame()
    dlg = wx.Dialog(parent, title=(mcp_mod.active_agent() or "KiGAD") + " — " + title, size=(720, 460),
                    style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
    lay = wx.BoxSizer(wx.VERTICAL)
    lay.Add(wx.StaticText(dlg, label="The assistant wants to apply this change to the board. Allow?"), 0, wx.ALL, 8)
    view = wx.TextCtrl(dlg, value=text, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP)
    view.SetFont(wx.Font(wx.FontInfo(9).Family(wx.FONTFAMILY_TELETYPE)))
    lay.Add(view, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
    btns = wx.BoxSizer(wx.HORIZONTAL)
    allow = wx.Button(dlg, wx.ID_OK, "Allow")
    allow_all = wx.Button(dlg, label="Allow all this session")
    allow_all.SetToolTip("Skip confirmations until KiCad is closed (the saved Auto-approve setting is not changed)")
    deny = wx.Button(dlg, wx.ID_CANCEL, "Deny")
    for b in (allow, allow_all, deny):
        btns.Add(b, 0, wx.LEFT, 6)
    lay.Add(btns, 0, wx.ALL | wx.ALIGN_RIGHT, 8)
    allow.SetDefault()

    def _allow_all(_e):
        global _session_auto_approve
        _session_auto_approve = True
        dlg.EndModal(wx.ID_OK)

    allow_all.Bind(wx.EVT_BUTTON, _allow_all)
    dlg.SetSizer(lay)
    dlg.CentreOnParent()
    try:
        return dlg.ShowModal() == wx.ID_OK
    finally:
        dlg.Destroy()


# ------------------------------------------------------------------ attachments (images, PDFs)

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")
PDF_EXTS = (".pdf",)
MAX_PDF_BYTES = 30 * 1024 * 1024   # Anthropic request limit is 32 MB
FILE_FILTER = "Images and PDF|*.png;*.jpg;*.jpeg;*.bmp;*.gif;*.webp;*.pdf|PDF (*.pdf)|*.pdf|All files|*.*"
MAX_IMAGE_DIM = 1568        # larger images are downscaled server-side anyway
MAX_PNG_B64 = 1_500_000     # ~1.1 MB binary; beyond this re-encode as JPEG


def is_attachable(path):
    return bool(path) and path.lower().endswith(IMAGE_EXTS + PDF_EXTS)


def encode_image(img):
    """wx.Image -> (media_type, base64 str). Downscales large images; falls back to JPEG when a
    PNG would be very big (photos). Returns None for an unreadable image."""
    if img is None or not img.IsOk():
        return None
    long_side = max(img.GetWidth(), img.GetHeight())
    if long_side > MAX_IMAGE_DIM:
        k = MAX_IMAGE_DIM / float(long_side)
        img = img.Scale(max(int(img.GetWidth() * k), 1), max(int(img.GetHeight() * k), 1), wx.IMAGE_QUALITY_HIGH)

    def save(kind):
        buf = io.BytesIO()
        img.SaveFile(buf, kind)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    b64 = save(wx.BITMAP_TYPE_PNG)
    if len(b64) > MAX_PNG_B64:
        img.SetOption(wx.IMAGE_OPTION_QUALITY, 85)
        return "image/jpeg", save(wx.BITMAP_TYPE_JPEG)
    return "image/png", b64


class _FileDrop(wx.FileDropTarget):
    def __init__(self, panel):
        super().__init__()
        self.panel = panel

    def OnDropFiles(self, x, y, filenames):
        ok = False
        for p in filenames:
            if is_attachable(p):
                self.panel.add_file(p)
                ok = True
        return ok


# ------------------------------------------------------------------ chat panel

class ChatPanel(wx.Panel):
    USER_BG, BOT_BG, SYS_FG, TEXT_FG = "#1f5f4a", "#3a3f46", "#8a9099", "#f2f2f2"
    MAX_BUBBLES = 80            # older ones stay in the history file but are not re-rendered

    def __init__(self, parent):
        super().__init__(parent)
        self.bridge = MainBridge()
        self.worker = None
        self.transcript = []       # list of (role, text) shown in the panel
        self.current = None        # assistant text being streamed
        self.history = None        # history_mod.History for the board the panel currently shows
        self.pending = []          # attachments waiting to be sent: dicts with media_type, data, name, btn
        self._dirty = False
        self._welcomed = False
        self._telemetry_noticed = False
        history_mod.cleanup()

        lay = wx.BoxSizer(wx.VERTICAL)

        self.board_label = wx.StaticText(self, label="", style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE)
        self.board_label.SetFont(self.board_label.GetFont().Bold())
        lay.Add(self.board_label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)

        bar = wx.BoxSizer(wx.HORIZONTAL)
        self.auto_cb = wx.CheckBox(self, label="Auto-approve")
        self.auto_cb.SetToolTip("Auto-approve edits: skip the confirmation dialogs of tools that change the board")
        self.auto_cb.Bind(wx.EVT_CHECKBOX, self.on_auto_toggled)
        bar.Add(self.auto_cb, 0, wx.ALIGN_CENTER_VERTICAL)
        bar.AddStretchSpacer(1)
        for label, fn, tip in (("Settings", self.on_settings, "Provider, API key, model, effort, tokens, cache, MCP server"),
                               ("MCP connection", self.on_mcp, "Local MCP server status and client setup"),
                               ("Memory", self.on_memory, "View / edit what KiGAD remembers"),
                               ("Reset", self.on_reset, "Start a new conversation for this board")):
            b = wx.Button(self, label=label, style=wx.BU_EXACTFIT)
            b.SetToolTip(tip)
            b.Bind(wx.EVT_BUTTON, fn)
            bar.Add(b, 0, wx.LEFT, 3)
        lay.Add(bar, 0, wx.EXPAND | wx.ALL, 4)

        self.view = wx.html.HtmlWindow(self, style=wx.html.HW_SCROLLBAR_AUTO | wx.BORDER_THEME)
        self.view.Bind(wx.html.EVT_HTML_LINK_CLICKED, lambda e: webbrowser.open(e.GetLinkInfo().GetHref()))
        gui_font = wx.SystemSettings.GetFont(wx.SYS_DEFAULT_GUI_FONT)
        self.view.SetStandardFonts(gui_font.GetPointSize(), gui_font.GetFaceName(), "Consolas")
        self.page_bg = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
        dark = (self.page_bg.Red() + self.page_bg.Green() + self.page_bg.Blue()) < 384
        self.page_bg_html = self.page_bg.GetAsString(wx.C2S_HTML_SYNTAX)
        self.sys_fg = self.SYS_FG if dark else "#5f6670"
        lay.Add(self.view, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)

        self.attach_row = wx.BoxSizer(wx.HORIZONTAL)
        lay.Add(self.attach_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        self.input = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_RICH2, size=(-1, 84))
        self.input.SetHint("Ask about the board or tell KiGAD what to design…  (Ctrl+Enter to send · paste or drop images and PDFs)")
        self.input.Bind(wx.EVT_KEY_DOWN, self.on_input_key)
        lay.Add(self.input, 0, wx.EXPAND | wx.ALL, 4)

        # The status text has a line of its own: it can be long ("Thinking: ..."), and a label that
        # resizes itself next to the buttons ends up drawn over them.
        self.status = wx.StaticText(self, label="", style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        lay.Add(self.status, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        bottom = wx.BoxSizer(wx.HORIZONTAL)
        bottom.AddStretchSpacer(1)
        self.attach_btn = wx.Button(self, label="Attach…")
        self.attach_btn.SetToolTip("Attach images or PDF files (datasheets, layout guidelines) to the next message")
        self.attach_btn.Bind(wx.EVT_BUTTON, self.on_attach)
        bottom.Add(self.attach_btn, 0, wx.RIGHT, 4)
        self.send_btn = wx.Button(self, label="Send")
        self.send_btn.Bind(wx.EVT_BUTTON, self.on_send_or_stop)
        bottom.Add(self.send_btn, 0)
        lay.Add(bottom, 0, wx.EXPAND | wx.ALL, 4)
        self.SetSizer(lay)

        for target in (self, self.view, self.input):
            target.SetDropTarget(_FileDrop(self))

        self.render_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_render_timer, self.render_timer)
        self.board_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_board_timer, self.board_timer)
        self.board_timer.Start(2500)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.on_destroy)

        self.sync_from_config()
        self.refresh_board_label()
        self.load_history()
        self.show_welcome()

    def on_destroy(self, e):
        if e.GetEventObject() is self:
            self.render_timer.Stop()
            self.board_timer.Stop()
            get_agent().stop()
        e.Skip()

    # -- helpers
    @property
    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def sync_from_config(self):
        self.auto_cb.SetValue(get_agent().cfg.auto_approve)

    def refresh_board_label(self):
        ref = current_ref()
        self.board_label.SetLabel(ref.title)
        self.board_label.SetToolTip(ref.path or "The board has not been saved yet")

    def on_board_timer(self, _e):
        """The user may open another board in the same editor window: follow it."""
        if self.busy or not self.IsShownOnScreen():
            return
        try:
            self.refresh_board_label()
            self.load_history()
        except Exception:
            pass

    def show_welcome(self):
        cfg = get_agent().cfg
        if cfg.telemetry and not self._telemetry_noticed:
            self._telemetry_noticed = True
            self.append_system("Anonymous usage and error statistics are on. You can turn them off in Settings.")
        if not cfg.has_api_key:
            self.append_system("No %s API key set. Open Settings, paste the key and Save." % cfg.provider_label)
            return
        self.append_system(f"KiGAD {VERSION} · {cfg.provider_label} · {cfg.model} · effort {cfg.effort}"
                           + (" · MCP server on" if cfg.mcp else "")
                           + ". Ask about the board or tell me what to design.")
        if self._welcomed:
            return
        self._welcomed = True
        if cfg.keys_imported_from and cfg.api_key_source == "config":
            self.append_system("Using the API key you stored for %s. Change it in Settings." % cfg.keys_imported_from)
        spent = metrics.spend_summary()
        if spent:
            self.append_system("Spent with KiGAD so far: %s." % spent)

    def append_system(self, text):
        self.transcript.append(("system", text))
        self.render()

    def load_history(self, force=False):
        """Show the stored transcript of the open board (called when the panel opens or the board changes)."""
        h = history_mod.History(current_ref())
        if self.history is not None and self.history.key == h.key and not force:
            return
        switching = self.history is not None
        self.history = h
        self.transcript = [(e["role"], e["text"]) for e in h.tail()]
        if self.transcript:
            self.transcript.append(("system", "— earlier conversation restored; %d lines kept in %s —"
                                    % (len(h.entries), h.path)))
        self.render()
        if switching:
            self.show_welcome()

    def clear_history(self):
        if self.history is not None:
            self.history.clear()
        self.transcript.clear()
        self.current = None
        self.render()

    # -- rendering (WhatsApp style: assistant left, user right, system notes centred)
    def _bubble(self, role, text):
        if role == "system":
            return ('<table width="100%%" cellpadding="2"><tr><td align="center">'
                    '<font color="%s" size="-1">%s</font></td></tr></table>' % (self.sys_fg, html_escape(text)))
        user = role == "user"
        body = html_escape(text).replace("\n", "<br>") if user else \
            markdown.to_html(text, images_dir(), self._image_width())
        bg, who = (self.USER_BG, "You") if user else (self.BOT_BG, "KiGAD")
        bubble = ('<table width="100%%" cellpadding="7" cellspacing="0" bgcolor="%s"><tr><td>'
                  '<font color="#c9ced6" size="-1"><b>%s</b></font>%s'
                  '<font color="%s">%s</font></td></tr></table>'
                  % (bg, who, "<br>" if user else "", self.TEXT_FG, body))
        spacer = '<td width="14%"></td>'
        cells = (spacer + "<td>" + bubble + "</td>") if user else ("<td>" + bubble + "</td>" + spacer)
        return '<table width="100%%" cellpadding="0" cellspacing="4"><tr>%s</tr></table>' % cells

    def _image_width(self):
        """Width for pictures inside a bubble. wx.html sizes images in DPI-independent pixels, the
        window reports physical ones."""
        try:
            scale = self.view.GetDPIScaleFactor()
        except Exception:
            scale = 1.0
        return max(int(self.view.GetClientSize().width / max(scale, 1.0) * 0.8) - 24, 160)

    def render(self):
        """Repaint soon; many calls (streaming) collapse into one repaint."""
        self._dirty = True
        if not self.render_timer.IsRunning():
            self.render_timer.StartOnce(120)

    def on_render_timer(self, _e):
        if not self._dirty:
            return
        self._dirty = False
        items = self.transcript[-self.MAX_BUBBLES:]
        parts = [self._bubble(r, t) for r, t in items]
        if self.current is not None:
            parts.append(self._bubble("assistant", self.current or "…"))
        _x, y = self.view.GetViewStart()
        _ux, uy = self.view.GetScrollPixelsPerUnit()
        at_bottom = (y + 2) * max(uy, 1) + self.view.GetClientSize().height >= self.view.GetVirtualSize().height
        self.view.Freeze()
        try:
            self.view.SetPage('<html><body bgcolor="%s">%s</body></html>' % (self.page_bg_html, "".join(parts)))
            if at_bottom or self.current is None:
                self.view.Scroll(0, self.view.GetScrollRange(wx.VERTICAL))
            else:
                self.view.Scroll(0, y)
        finally:
            self.view.Thaw()

    def on_input_key(self, ev):
        key = ev.GetKeyCode()
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and ev.ControlDown():
            self.on_send()
            return
        if key == ord("V") and ev.ControlDown() and self.paste_attachment():
            return
        ev.Skip()

    # -- attachments
    def paste_attachment(self):
        """Ctrl+V: an image or image / PDF files on the clipboard become attachments. Returns False
        when the clipboard holds ordinary text (the text control pastes it)."""
        if not wx.TheClipboard.Open():
            return False
        try:
            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_FILENAME)):
                data = wx.FileDataObject()
                if wx.TheClipboard.GetData(data):
                    paths = [p for p in data.GetFilenames() if is_attachable(p)]
                    for p in paths:
                        self.add_file(p)
                    if paths:
                        return True
            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)) and \
                    not wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_UNICODETEXT)):
                data = wx.BitmapDataObject()
                if wx.TheClipboard.GetData(data):
                    self.add_image(data.GetBitmap().ConvertToImage())
                    return True
        finally:
            wx.TheClipboard.Close()
        return False

    def _add_pending(self, media_type, data, name, label, tip, bitmap=None):
        btn = wx.Button(self, label=label, style=wx.BU_EXACTFIT)
        if bitmap is not None:
            btn.SetBitmap(wx.BitmapBundle(bitmap))
        btn.SetToolTip(tip + " - click to remove")
        entry = {"media_type": media_type, "data": data, "name": name, "btn": btn}
        btn.Bind(wx.EVT_BUTTON, lambda e: self.remove_attachment(entry))
        self.pending.append(entry)
        self.attach_row.Add(btn, 0, wx.RIGHT, 4)
        self.Layout()

    def add_image(self, img):
        enc = encode_image(img)
        if enc is None:
            self.append_system("Could not read the image.")
            return
        k = 40.0 / max(img.GetWidth(), img.GetHeight(), 1)
        thumb = img.Scale(max(int(img.GetWidth() * k), 1), max(int(img.GetHeight() * k), 1), wx.IMAGE_QUALITY_HIGH)
        self._add_pending(enc[0], enc[1], None, "", "%d×%d image" % (img.GetWidth(), img.GetHeight()), wx.Bitmap(thumb))

    def add_pdf(self, path):
        name = os.path.basename(path)
        try:
            size = os.path.getsize(path)
            if size > MAX_PDF_BYTES:
                self.append_system("%s is %.1f MB; PDFs over %d MB cannot be sent." %
                                   (name, size / 1048576.0, MAX_PDF_BYTES // 1048576))
                return
            with open(path, "rb") as f:
                raw = f.read()
        except Exception as ex:
            self.append_system("Could not read %s: %s" % (name, ex))
            return
        if not raw.startswith(b"%PDF"):
            self.append_system("%s does not look like a PDF file." % name)
            return
        self._add_pending("application/pdf", base64.b64encode(raw).decode("ascii"), name,
                          name if len(name) <= 22 else name[:19] + "…", "%s (%.1f MB)" % (name, size / 1048576.0))

    def add_file(self, path):
        """Attach a local image or PDF file (from a drop, a paste or the Attach… button)."""
        low = path.lower()
        if low.endswith(PDF_EXTS):
            self.add_pdf(path)
        elif low.endswith(IMAGE_EXTS):
            img = wx.Image(path)
            if not img.IsOk():
                self.append_system("Could not read image %s." % path)
            else:
                self.add_image(img)
        else:
            self.append_system("Only images and PDF files can be attached (%s)." % path)

    def on_attach(self, _e):
        with wx.FileDialog(self, "Attach files", wildcard=FILE_FILTER,
                           style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                for p in dlg.GetPaths():
                    self.add_file(p)
        self.input.SetFocus()

    def remove_attachment(self, entry):
        if entry in self.pending:
            self.pending.remove(entry)
        self.attach_row.Detach(entry["btn"])
        entry["btn"].Destroy()
        self.Layout()

    def clear_attachments(self):
        for e in list(self.pending):
            self.remove_attachment(e)

    # -- actions
    def on_auto_toggled(self, _e):
        config_mod.save_settings(auto_approve=self.auto_cb.GetValue())
        reload_config()

    def on_settings(self, _e=None):
        with SettingsDialog(self) as dlg:
            dlg.ShowModal()

    def on_mcp(self, _e=None):
        with McpDialog(self) as dlg:
            dlg.ShowModal()

    def on_memory(self, _e=None):
        with MemoryDialog(self) as dlg:
            dlg.ShowModal()

    def on_reset(self, _e=None):
        if self.busy:
            return
        get_agent().reset(current_ref())
        self.transcript.clear()
        self.current = None
        self.refresh_board_label()
        self.append_system("Conversation reset; the board snapshot will be re-read on the next question. "
                           "(Saved history is kept - clear it from Memory if needed.)")

    def on_send_or_stop(self, _e=None):
        if self.busy:
            get_agent().stop()
            self.status.SetLabel("Stopping…")
        else:
            self.on_send()

    def on_send(self):
        if self.busy:
            return
        text = self.input.GetValue().strip()
        attachments = [(e["media_type"], e["data"], e["name"]) for e in self.pending]
        if not text and not attachments:
            return
        if pcbnew.GetBoard() is None:
            self.append_system("No board is open in the PCB editor.")
            return
        if mcp_mod.call_in_flight():
            self.append_system("An MCP client is running a tool - send the question again when it finishes.")
            return
        cfg = reload_config()
        if not cfg.has_api_key:
            self.append_system("No %s API key set - opening Settings…" % cfg.provider_label)
            with SettingsDialog(self) as dlg:
                dlg.ShowModal()
            cfg = reload_config()
            if not cfg.has_api_key:
                self.append_system("Still no API key - the question was not sent. Open Settings, paste the key of the "
                                   "provider you use and Save.")
                return
        if not mcp_mod.try_start_chat():
            self.append_system("Wait for the active MCP request to finish.")
            return
        self.input.Clear()
        self.clear_attachments()
        self.refresh_board_label()
        self.load_history()            # switch transcript if another board was opened
        shown = text
        if attachments:
            n_img = sum(1 for mt, _d, _n in attachments if mt != "application/pdf")
            pdfs = [n or "document.pdf" for mt, _d, n in attachments if mt == "application/pdf"]
            bits = []
            if n_img:
                bits.append("%d image%s" % (n_img, "" if n_img == 1 else "s"))
            if pdfs:
                bits.append("PDF: " + ", ".join(pdfs))
            marker = "[attached: " + "; ".join(bits) + "]"
            shown = (text + "\n" + marker) if text else marker
        self.transcript.append(("user", shown))
        if self.history is not None:
            self.history.append("user", shown)
        self.current = ""
        self.render()
        self.send_btn.SetLabel("Stop")
        self.status.SetLabel("Thinking…")

        ref = current_ref()
        agent = get_agent()
        bridge = self.bridge
        commit = _committer.run if _committer is not None else None

        def work():
            try:
                agent.ask(ref, text,
                          output=lambda t: wx.CallAfter(self.on_text, t),
                          status=lambda t: wx.CallAfter(self.on_status, t),
                          main_call=bridge.call,
                          confirm=lambda title, body: bridge.call(lambda: confirm_dialog(title, body)),
                          commit=commit,
                          attachments=attachments,
                          show_image=lambda data, tool: wx.CallAfter(self.on_image, data, tool))
            except Exception as ex:
                log.write("turn failed: " + traceback.format_exc(limit=8))
                wx.CallAfter(self.on_failed, str(ex))
            finally:
                wx.CallAfter(self.on_done)

        self.worker = threading.Thread(target=work, name="kigad-turn", daemon=True)
        self.worker.start()

    def on_status(self, text):
        if _alive(self):
            self.status.SetLabel(text)
            self.status.SetToolTip(text if len(text) > 40 else "")      # the line may be cut short

    def on_text(self, t):
        if not _alive(self):
            return
        if self.current is None:
            self.current = ""
        self.current += t
        self.render()

    def on_image(self, b64_png, tool):
        """A picture a tool produced for the model: show it to the user as well."""
        if not _alive(self):
            return
        try:
            path = save_chat_image(b64_png)
        except Exception:
            return
        self.on_text("\n\n![%s](%s)\n\n" % (_IMAGE_CAPTIONS.get(tool, tool), path.replace("\\", "/")))

    def on_failed(self, msg):
        if not _alive(self):
            return
        self.current = (self.current or "") + "\n\n**Error:** " + msg.split("\n")[0]
        self.render()

    def on_done(self):
        mcp_mod.chat_busy = False
        if not _alive(self):
            return
        if self.current is not None:
            if self.current.strip():
                self.transcript.append(("assistant", self.current))
                if self.history is not None:
                    self.history.append("assistant", self.current)
            self.current = None
        self.render()
        self.status.SetLabel("")
        self.send_btn.SetLabel("Send")
        self.input.SetFocus()


# ------------------------------------------------------------------ showing the panel

def _aui_manager(frame):
    try:
        return wx.aui.AuiManager.GetManager(frame)
    except Exception:
        return None


def _dock(frame):
    """Put the panel into the PCB editor's own docking system (like the Properties panel)."""
    global _panel
    mgr = _aui_manager(frame)
    if mgr is None:
        return False
    pane = mgr.GetPane(PANE_NAME)
    if pane.IsOk() and _alive(_panel):
        pane.Show(True)
        mgr.Update()
        return True
    panel = ChatPanel(frame)
    # Layer 10 is outside KiCad's own side panels (Appearance / Selection Filter sit on layer 4),
    # so the chat gets a full-height column of its own at the right edge.
    info = (wx.aui.AuiPaneInfo().Name(PANE_NAME).Caption("KiGAD").Right().Layer(10).Position(0)
            .BestSize(wx.Size(440, 700)).MinSize(wx.Size(340, 300)).FloatingSize(wx.Size(480, 720))
            .CloseButton(True).MaximizeButton(False).Floatable(True).Dockable(True).DestroyOnClose(False))
    if not mgr.AddPane(panel, info):
        panel.Destroy()
        return False
    mgr.Update()
    _panel = panel
    return True


def _floating(frame):
    global _panel, _float
    if _alive(_float) and _alive(_panel):
        _float.Show()
        _float.Raise()
        return
    style = wx.DEFAULT_FRAME_STYLE | (wx.FRAME_FLOAT_ON_PARENT if frame is not None else 0)
    _float = wx.Frame(frame, title="KiGAD", size=(480, 720), style=style)
    _panel = ChatPanel(_float)
    sizer = wx.BoxSizer(wx.VERTICAL)
    sizer.Add(_panel, 1, wx.EXPAND)
    _float.SetSizer(sizer)
    # Closing the window only hides it, so the conversation on screen survives.
    _float.Bind(wx.EVT_CLOSE, lambda e: _float.Hide() if e.CanVeto() else e.Skip())
    _float.Show()


def show_chat():
    """Open (or bring back) the chat panel. Returns the ChatPanel."""
    frame = pcb_frame()
    cfg = get_agent().cfg
    docked = False
    if cfg.dock_panel and frame is not None and not (_alive(_float) and _float.IsShown()):
        try:
            docked = _dock(frame)
        except Exception:
            log.write("docking failed, using a floating window:\n" + traceback.format_exc(limit=6))
    if not docked:
        _floating(frame)
    _panel.refresh_board_label()
    _panel.load_history()
    _panel.input.SetFocus()
    return _panel
