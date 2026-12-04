# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""One real, cheap turn against the configured API (costs a few cents): checks that the request
shape is accepted, the answer streams, a tool round-trip works, the prompt cache is read on the
second call and the cost line adds up. No GUI.

    "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" tests\\live_api.py <copy of project>.kicad_pcb [--key-from FreeGAD] [--model ID]

The key comes from KiGAD's own config / environment; --key-from borrows the key stored for a
sister plugin without touching KiGAD's config (useful together with KIGAD_HOME=<scratch>).
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ["KIGAD_NO_REGISTER"] = "1"

import pcbnew   # noqa: E402

args = sys.argv[1:]
board = pcbnew.LoadBoard(args[0])
pcbnew.GetBoard = lambda: board

from kigad import agent as agent_mod, config, dpapi, project   # noqa: E402

if "--key-from" in args:
    app = args[args.index("--key-from") + 1]
    with open(os.path.join(os.environ["APPDATA"], app, "config.json"), "r", encoding="utf-8-sig") as f:
        os.environ["ANTHROPIC_API_KEY"] = dpapi.unprotect(json.load(f)["apiKeyEnc"])

cfg = config.Config.load()
cfg.provider = config.PROVIDER_ANTHROPIC
if "--model" in args:
    cfg.anthropic_model = args[args.index("--model") + 1]
cfg.effort = "low"
cfg.max_tokens = 6000
print("model:", cfg.model, "| key source:", cfg.api_key_source, "| cache ttl:", cfg.cache_ttl)
if not cfg.has_api_key:
    sys.exit("no API key available")

agent = agent_mod.Agent(cfg)
ref = project.of(board)
chunks, statuses = [], []


def run(prompt):
    del chunks[:]
    agent.ask(ref, prompt, output=chunks.append, status=statuses.append, main_call=lambda fn: fn(),
              confirm=lambda title, text: False)
    return "".join(chunks)


text = run("Use the get_net tool on GND, then tell me in two sentences how many pads GND has and whether it is "
           "fully connected. Do not save any notes.")
print("---- answer 1 (%d stream chunks)\n%s" % (len(chunks), text))
text = run("Without calling tools: which footprint has the most pads according to the snapshot?")
print("---- answer 2 (%d stream chunks)\n%s" % (len(chunks), text))
s = agent._states[ref.key]
print("---- history:", [(m["role"], [b.get("type") for b in m["content"]] if isinstance(m["content"], list) else "text")
                        for m in s.history])
print("statuses seen:", sorted(set(x.split(":")[0] for x in statuses)))
print("session cost: $%.4f" % agent.session_cost)
