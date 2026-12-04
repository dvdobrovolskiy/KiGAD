# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Token and money accounting. This module stores local totals and feeds the cost line
shown after every answer and the running totals in %APPDATA%/KiGAD/usage.json."""
import datetime
import json
import os
import time

from . import config

# USD per 1M tokens: input, output, cache read, 5-minute cache write, 1-hour cache write
# (list prices; estimate only). Matched by prefix after stripping an OpenRouter-style "vendor/"
# prefix; longer ids first.
PRICES = [
    ("claude-fable-5-1", (10, 50, 0.25, 12.5, 20)), ("claude-mythos-5-1", (10, 50, 0.25, 12.5, 20)),
    ("claude-fable-5", (10, 50, 1, 12.5, 20)), ("claude-mythos-5", (10, 50, 1, 12.5, 20)),
    ("claude-opus-5-5", (4, 20, 0.2, 5, 8)), ("claude-opus-5", (5, 25, 0.5, 6.25, 10)),
    ("claude-opus-4-8", (5, 25, 0.5, 6.25, 10)), ("claude-opus-4-7", (5, 25, 0.5, 6.25, 10)),
    ("claude-opus-4-6", (5, 25, 0.5, 6.25, 10)),
    ("claude-sonnet-5-5", (2, 10, 0.2, 2.5, 4)), ("claude-sonnet-5", (2, 10, 0.2, 2.5, 4)),
    ("claude-sonnet-4-6", (3, 15, 0.3, 3.75, 6)), ("claude-haiku-4-5", (1, 5, 0.1, 1.25, 2)),
    ("gpt-5-mini", (0.25, 2, 0.025, 0, 0)), ("gpt-5-nano", (0.05, 0.4, 0.005, 0, 0)), ("gpt-5", (1.25, 10, 0.125, 0, 0)),
    ("gpt-4.1-mini", (0.4, 1.6, 0.1, 0, 0)), ("gpt-4.1", (2, 8, 0.5, 0, 0)),
    ("o4-mini", (1.1, 4.4, 0.275, 0, 0)), ("o3", (2, 8, 0.5, 0, 0)),
]


def price_of(model):
    mid = (model or "").strip().lower().split("/")[-1]
    for old, new in (("claude-opus-4.", "claude-opus-4-"), ("claude-sonnet-4.", "claude-sonnet-4-"),
                     ("claude-haiku-4.", "claude-haiku-4-"), ("claude-opus-5.", "claude-opus-5-"),
                     ("claude-sonnet-5.", "claude-sonnet-5-"), ("claude-fable-5.", "claude-fable-5-")):
        mid = mid.replace(old, new)
    for prefix, p in PRICES:
        if mid.startswith(prefix):
            return p
    return None


def estimate_cost(model, usage):
    """List-price estimate of one API call from its usage block, or None when the model's price
    is unknown (OpenRouter reports the real cost instead)."""
    p = price_of(model)
    if p is None:
        return None
    u = usage or {}
    inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    read, write = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
    detail = u.get("cache_creation") or {}
    w1h = int(detail.get("ephemeral_1h_input_tokens") or 0)
    w5m = max(write - w1h, 0)
    return (inp * p[0] + out * p[1] + read * p[2] + w5m * p[3] + w1h * p[4]) / 1e6


class TurnMetrics:
    """Accumulated by the agent during one user turn."""

    def __init__(self, model, user_price=None):
        self.t0 = time.time()
        self.model = model
        self.user_price = user_price   # config.ModelPrice entered in Settings for a model the table does not know
        self.api_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_create = 0
        self.context_tokens = 0      # size of the last request (what the next one will re-read)
        self.tools = []
        self.cost_usd = 0.0
        self.cost_known = True       # False once a call could not be priced
        self.served_by = None
        self.fallback = False

    def api(self, resp):
        self.api_calls += 1
        u = (resp or {}).get("usage") or {}
        inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
        cr, cw = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
        self.input_tokens += inp
        self.output_tokens += out
        self.cache_read += cr
        self.cache_create += cw
        self.context_tokens = inp + cr + cw + out
        served = (resp or {}).get("model") or self.model
        self.served_by = served
        cost = None
        if u.get("cost_usd") is not None:               # OpenRouter: the real charge
            try:
                cost = float(u["cost_usd"])
            except Exception:
                cost = None
        if cost is None:
            cost = estimate_cost(served, u)
            if cost is None:
                cost = estimate_cost(self.model, u)
            if cost is None and self.user_price is not None:
                cost = self.user_price.cost(inp, out, cr, cw)
        if cost is None:
            self.cost_known = False
        else:
            self.cost_usd += cost

    def tool(self, name, seconds, ok):
        self.tools.append({"name": name, "s": round(seconds, 2), "ok": bool(ok)})


# ------------------------------------------------------------------ running totals

def usage_path():
    return os.path.join(config.app_dir(), "usage.json")


def load_totals():
    try:
        with open(usage_path(), "r", encoding="utf-8") as f:
            o = json.load(f)
        return o if isinstance(o, dict) else {}
    except Exception:
        return {}


def record(cost_usd, m):
    """Add one turn to usage.json: all-time and per-month spend and token counts."""
    try:
        o = load_totals()
        month = datetime.date.today().strftime("%Y-%m")
        for bucket in (o.setdefault("total", {}), o.setdefault("months", {}).setdefault(month, {})):
            bucket["usd"] = round(float(bucket.get("usd") or 0) + float(cost_usd or 0), 6)
            bucket["turns"] = int(bucket.get("turns") or 0) + 1
            bucket["input_tokens"] = int(bucket.get("input_tokens") or 0) + m.input_tokens + m.cache_read + m.cache_create
            bucket["output_tokens"] = int(bucket.get("output_tokens") or 0) + m.output_tokens
        months = o["months"]
        for old in sorted(months)[:-24]:
            del months[old]
        os.makedirs(config.app_dir(), exist_ok=True)
        tmp = usage_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(o, f, indent=1)
        os.replace(tmp, usage_path())
    except Exception:
        pass


def spend_summary():
    """'$1.23 this month, $4.56 in total' or None when nothing was spent yet."""
    o = load_totals()
    total = float((o.get("total") or {}).get("usd") or 0)
    if total <= 0:
        return None
    month = datetime.date.today().strftime("%Y-%m")
    this = float(((o.get("months") or {}).get(month) or {}).get("usd") or 0)
    return "${:.2f} this month, ${:.2f} in total".format(this, total)
