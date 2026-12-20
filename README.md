# KiGAD — Use your AI agent to design in KiCad

Open your project folder in Codex, Claude Code, or another local agent. KiGAD lets it inspect and edit the live board in KiCad 10 on Windows. Open a board in the PCB Editor and ask for a routing check.

> Use KiGAD. Check which board I have open, show me which pads still need routing, and run the design-rule check. What should I fix first?

As folks from KiCAD team struggle to add plugin system for schematics and we needed some more improvements current addon works only with slightly modified version of KiCAD. Sources and releases at https://github.com/dvdobrovolskiy/KiCAD

## Eight agents place and route an STM32 board

<a href="https://github.com/dvdobrovolskiy/KiGAD/releases/download/v1.0.5/KiGAD-Pulse-32-8-agents.mp4">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="docs/demo/pulse-32-still.webp">
    <img src="docs/demo/pulse-32.webp" width="960" alt="Eight colored pointers place components and route copper tracks between the STM32G071 and 32 LED channels in KiCad.">
  </picture>
</a>

Eight MCP sessions work on the same board in real time. They place 70 footprints and route 236 track segments with two vias. KiCad’s unrouted count drops from 111 to zero.

The colored pointers follow each agent’s work in a modified KiCad PCB Editor. [Download the 52-second video (MP4, 1080p, 60 fps)](https://github.com/dvdobrovolskiy/KiGAD/releases/download/v1.0.5/KiGAD-Pulse-32-8-agents.mp4)

## Try it with your agent

For the first session, enable **Settings → Local MCP server** in the PCB plugin and register it with your agent. For work on an unsaved schematic, connect to the separate schematic server in KiGAD-host. [Connect your PCB agent](#claude-code-and-other-mcp-clients) · [Connect to the live schematic](docs/schematic-live.md#local-schematic-mcp-server)

**Other plugins in the GAD family**

[AutoGAD for AutoCAD](https://github.com/dvdobrovolskiy/AutoGAD) · [FreeGAD for FreeCAD](https://github.com/dvdobrovolskiy/FreeGAD) · [ArchiGAD for Archicad](https://github.com/dvdobrovolskiy/ArchiGAD) · [RevitGAD for Revit](https://github.com/dvdobrovolskiy/RevitGAD)

**PCB editing on stock KiCad 10.** Download the PCB package from the
[latest KiGAD release](https://github.com/dvdobrovolskiy/KiGAD/releases/latest) and open
**Plugin and Content Manager → Install from File**. This plugin also works with saved schematic files.

**Live schematic editing requires KiGAD-host**, our unofficial fork of KiCad® 10.0.7.
It lets KiGAD read unsaved changes on the open sheet, apply edits with native Undo, and start
the optional local MCP server when KiCad opens. [KiGAD-host source and build instructions](https://github.com/dvdobrovolskiy/KiGAD-host)

Build and launch the modified host, enable KiCad’s IPC API, and extract the schematic ZIP from
the KiGAD release into your KiCad 10 user `plugins` directory. Its top-level folder is
`com.kigad.schematic`. From a source checkout, `install-full.ps1` installs both extensions.
For sheet reconnection and local MCP setup, see the [live schematic guide](docs/schematic-live.md).

by Dmitriy Dobrovolskiy · https://github.com/dvdobrovolskiy/KiGAD · Free, AGPL-3.0

![KiGAD docked in the PCB editor](docs/screenshot.png)

A persistent, in-CAD AI agent for KiCad. It sees the board **and the schematic it comes from**, answers
questions about them, and (with confirmation) designs with you: draws or changes the schematic, brings the
parts onto the board, draws the outline, places, routes, pours zones and runs ERC / DRC — all from a chat panel
docked in the PCB editor.
Backed by the Claude API (`claude-opus-5-5` by default) — or any OpenAI-compatible API (OpenAI, OpenRouter, a
local server) — with a tool-use loop over the **live** board.

On stock KiCad 10 for Windows, the PCB panel applies board edits live with native Undo. It reads
saved schematics through `kicad-cli` and edits their files, with KiCad checking each edit.
See *Working with the schematic* below for this file-based workflow.

## What the AI can do inside KiCad

- **See the board** — a compact snapshot goes into every conversation: layers, outline, counts, design
  constraints and net classes, the footprint table (reference, value, footprint, side, position, rotation,
  courtyard size, schematic sheet), the net table and zones. Tools read the live details: every pad of a
  footprint (pin name and electrical type included), a net's pads / tracks / copper islands, the ratsnest,
  tracks, zones, graphics, stackup, the custom rules file, what you have selected.
- **See the schematic** — `get_schematic` reads the project's schematic exactly as "Update PCB from Schematic"
  does: sheets, every component with value / footprint / fields / datasheet, every pin with its name, type and
  net. `view_schematic` renders the sheets to images, so the model also *looks* at the circuit as you drew it
  (signal flow, grouping, your notes), with zoom. `compare_with_schematic` is the parity check.
- **Draw and change the schematic** — `edit_schematic` adds symbols from the libraries, connects pins with
  net labels or wires, marks no-connects, changes values / footprints / fields, removes parts; `search_symbols`
  and `get_symbol` find parts and their pins, `get_schematic_layout` shows what is where on a sheet, `run_erc`
  runs KiCad's electrical rules check. A board with no schematic gets one on the first edit. Details below.
- **See the layout** — `take_screenshot` draws the board for the model: copper layers in colour, courtyards
  with reference labels, pad numbers when zoomed in, the ratsnest, and a millimetre grid so positions can be
  read back as coordinates. It can zoom to a region or to named parts, highlight one net, or capture the
  editor window as you see it.
- **Design the PCB from the schematic**
  - `sync_from_schematic` — the F8 step: loads missing footprints from the libraries, links them to their
    symbols, sets values, fields and pad nets; optionally replaces changed footprints / removes stale ones.
  - `set_board_outline` — rectangle (rounded corners), circle or polygon on Edge.Cuts.
  - `place_footprints` — batch move / rotate / flip; reports courtyard overlaps and parts outside the outline.
  - `add_tracks` — hand routing in batches; points are coordinates or pad references (`"U1.5"`), widths and
    via sizes come from the net class; refuses to short a pad of another net.
  - `autoroute` — a built-in grid autorouter (KiCad has none): shortest paths with 45° moves and vias,
    net-class width and clearance, respects pads, existing copper, copper text, the board edge and keep-outs.
    Good for simple and medium boards and for finishing what is left after the critical nets.
  - `add_zone` / `fill_zones` — copper pours (GND plane) and keep-out rule areas.
  - `run_drc` — KiCad's own DRC on the live board; the model fixes what it finds and re-checks.
  - `delete_tracks`, `delete_items`, `search_footprints`, `get_library_footprint`, `focus`.
  - `run_python` — anything else through KiCad's `pcbnew` API (net classes and rules, silkscreen text,
    fields, teardrops, bulk edits), with helpers pre-bound.
- **Review board changes before applying them.** Unless auto-approval is enabled, KiGAD asks
  for confirmation. Chat groups each board tool into one edit. Visual MCP editing can create
  several Undo steps. Save your board in KiCad or explicitly request `save_board` through MCP.
- **Remember** — notes saved with `remember` come back in later sessions: per-user notes (your fab house and
  its rules, favourite packages, track widths, how you like answers) and per-board notes (what the board is,
  constraints, decisions made). Boards are keyed by the UUID of the root schematic sheet, so notes survive
  renames and moves. Nothing is written into the project files.
- **Read what you attach** — paste or drop screenshots and images, attach PDFs (a datasheet's layout
  recommendation, a mechanical drawing, a fab's capability sheet): the model reads the text and sees the pages.

Pictures the tools render for the model (the board, schematic sheets) are shown in the chat as well, so you
see what it is looking at; click one to open it full size.

Typical requests:

- "Draw a schematic: USB-C 5 V in, AMS1117-3.3, an ESP32-C3 module with boot and reset buttons, one status LED.
  Then make the board, 40×30 mm."
- "Add a 100 nF decoupling capacitor at every VDD pin of U3 and put them next to the pins on the board."
- "The footprint of J2 is wrong, it should be a JST-PH 4-pin. Fix it in the schematic and update the board."

- "Design this board from the schematic: 2 layers, 60×40 mm, USB connector on the left edge, 4 M3 holes."
- "Place the decoupling capacitors next to the pins they belong to and show me."
- "Route everything except GND, then pour GND on the bottom layer and run DRC."
- "Why is net VBUS not fully connected?" · "Which parts are still missing on the board?"
- "What track width do I need for 2 A on 1 oz outer copper with 10 °C rise?"
- "Remember that I order from JLCPCB: 0.15 mm clearance, 0.3 mm min via drill."

## Working with the schematic

KiCad 10 cannot be scripted from inside its schematic editor, so KiGAD edits the `.kicad_sch` files and lets
KiCad be the judge of every change:

1. the edit is planned completely first (unknown symbol, wrong pin number, duplicate reference, part outside
   the sheet → nothing is written) and shown to you in the confirmation dialog;
2. the files it touches are backed up to `%APPDATA%\KiGAD\backups\<project>\`;
3. the sheets are written, `kicad-cli` re-saves the root sheet in KiCad's own format and exports the netlist —
   if KiCad rejects anything, the backup is restored;
4. the netlist that comes back is the result: the model is told which net every pin of the new parts ended up
   on and whether each requested connection really exists, then runs ERC and looks at the plotted sheet.

Connections are made with **net labels on the pins** by default (two pins with the same net name are
connected) — a schematic that is easy to read and cannot be mis-wired by geometry; drawn wires are available
for neighbouring parts. Symbol placement was verified against KiCad's netlist for all 12 rotation / mirror
combinations. Then `sync_from_schematic` brings the result onto the board.

Two things are different from board edits:

- **The Schematic Editor does not notice the files changing.** If the sheet is open there: save your work
  *before* asking for an edit, and use **File → Revert** *after* it (saving the stale sheet from the editor
  would overwrite the change). KiGAD detects the open sheet and reminds you in the dialog and in the answer.
- **Undo is `undo_schematic_edit`** ("undo the last schematic change"), which restores the backup — the
  editor's Ctrl+Z knows nothing about these edits. The last 30 edits per project are kept.

Not supported yet: creating hierarchical sheets, editing sheets that are used more than once in the hierarchy,
buses, and moving existing symbols (remove and add again).

## Cost & context

- **Prompt caching** — two cache breakpoints: one on the system prompt (persona + board snapshot), one on the
  conversation tail. Each tool iteration re-reads everything before it from cache at a fraction of the input
  price (5 % on Opus 5.5, 2.5 % on Fable 5.1). The conversation sent to the API is strictly append-only, which
  is what keeps the cache valid — and the model's thinking blocks, which newer Claude models verify.
  Settings has a **prompt cache lifetime** switch: 5 minutes (default, refreshed by every request) or 1 hour
  for slow, thoughtful sessions.
- **Money spent, per request** — every answer ends with a line like
  `3 calls · in 1,234 (+18,000 cache-read, 2,300 cache-write) · out 800 · ≈ $0.05 this turn, $0.21 this session`
  (list-price estimate from the token usage the API returns, priced for the model that actually served the
  call; OpenRouter reports the real charge; for a model the table does not know, enter its price in Settings
  — **Price, $ per 1M tokens** next to the model — or the line shows `cost n/a`). Monthly and all-time
  totals are kept in `%APPDATA%\KiGAD\usage.json` and shown in the panel and in Settings. Cache counts
  are read whichever way the server reports them: `prompt_tokens_details.cached_tokens` (OpenAI, OpenRouter,
  Groq), `prompt_cache_hit_tokens` (DeepSeek) or `cache_read_input_tokens` (LiteLLM and other proxies);
  against api.openai.com every request of a conversation carries the same `prompt_cache_key`, and Anthropic
  models behind OpenRouter get `cache_control` marks, so the tool iterations of a turn hit the cache.
- **OpenAI-compatible replies are streamed** too, so a long answer is not cut off by a proxy that drops silent
  connections; a server that refuses streaming is retried without it (`"stream": false` in `config.json`
  always asks for the reply in one piece). Parameters a server rejects (`reasoning_effort`,
  `max_completion_tokens`, …) are dropped and the request retried.
- **Streaming and Stop** — text appears while it is written, the status line shows what the model is thinking
  about or which tool runs, and **Stop** ends a turn cleanly between steps.
- **Long conversations** restart themselves from a fresh board snapshot plus the recent chat once they pass
  ~220k tokens, instead of trimming history in place (which would throw the cache away on every request).
- Tool results are capped at 14k characters; list tools page with `limit`.

## What it can't do (yet)

- **The panel is in the PCB editor only**, and schematic edits are file edits, not live ones: reload the sheet
  in the Schematic Editor (File → Revert) to see them. A live schematic API arrives with KiCad 11.
- **It reads the schematic as saved on disk** — save the schematic before asking for a sync or an edit.
- **Schematics it draws are functional rather than pretty**: parts on a grid, connected by net labels.
- **The autorouter is basic**: no rip-up and retry, no differential pairs, no length tuning. Dense or
  fine-pitch boards need hand routing (`add_tracks`), better placement, or an external router.
- **Windows only** for now (DPAPI key storage, the install script); the Python code itself is portable.
- **Needs your own API key and every turn costs money** — the panel shows how much. A local
  OpenAI-compatible server works too if you want zero API cost.
- **It uses KiCad's SWIG scripting API**, which KiCad plans to retire in favour of the IPC API after
  version 10. The tool layer will move to the IPC API when that can do the same job.
- It sees the board, not your screen — one snapshot per conversation plus what the tools read.

## Install

### Option A — script

```
pwsh -File install.ps1                    # copy the plugin + prompt for a key (if none is stored anywhere)
pwsh -File install.ps1 -SkipKey           # install without touching the key
pwsh -File install.ps1 -Version 10.0      # only this KiCad version (default: every version found)
pwsh -File install.ps1 -SetKey            # change the stored key only
pwsh -File install.ps1 -ApiKey sk-ant-... # non-interactive
pwsh -File install.ps1 -Uninstall         # remove the plugin (-Purge also deletes config / memory / history)
```

It copies `kigad\` to `Documents\KiCad\<version>\scripting\plugins\kigad`. Restart KiCad, open the PCB
editor: a **KiGAD** button appears on the top toolbar (also **Tools → External Plugins → KiGAD - AI
assistant**). If the button is hidden, enable it in **Preferences → PCB Editor → Plugins** (*Action Plugins* in older versions).

### Option B — Plugin and Content Manager package

`pwsh -File make_pcm.ps1` builds `dist\KiGAD-<version>-pcm.zip` (bumps the patch version in `version.txt` on
every build, like the FreeGAD / AutoGAD installers). Install it with **Plugin and Content Manager → Install
from File…**. Do not install both ways at once — KiCad would load the plugin twice.

## The panel

Same layout as FreeGAD: the transcript (your messages on the right, KiGAD's on the left with Markdown
rendered, system notes centred), an input box (**Ctrl+Enter** sends; paste or drop images and PDFs, or use
**Attach…**), a status line, **Send / Stop**. The top rows show the open board, the **Auto-approve** toggle and:

| Button | Does |
|---|---|
| Settings | Provider and its API key (Test / Remove, workspace ID), model, base URL, model price, effort (`low`…`max`), max output tokens, prompt cache lifetime, script time limit, refusal fallback, thinking in the status line, auto-approve, docked / floating panel, local MCP server |
| MCP connection | Local server status, URL and a copyable Claude Code setup example |
| Memory | What KiGAD remembers about this board and about you; delete / clear; clear chat history |
| Reset | Forget the current chat and re-read the board on the next question |

The panel docks into the PCB editor like the Appearance panel (drag it out to float it, or untick *Dock the
chat inside the PCB editor window* in Settings for a separate window).

## API key and provider

KiGAD talks to one of two kinds of API: **Anthropic** (Claude, the default) or any **OpenAI-compatible**
endpoint — OpenAI itself (`https://api.openai.com/v1`), OpenRouter (`https://openrouter.ai/api/v1`, model ids
like `anthropic/claude-opus-5.5`) or a local server. Both keys can be stored, so switching is just a setting
(effort is sent to OpenAI-compatible APIs as `reasoning_effort`). A key is needed once per Windows user:

- **Settings** in the panel: pick the provider, paste the key, *Test* checks it against the API without
  spending tokens, *Save* stores it (the panel opens Settings by itself when you send a question without a key);
- `install.ps1 -SetKey`;
- or the `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` environment variables (used when nothing is stored);
- **if you already use FreeGAD or AutoGAD, nothing to do**: on its first run KiGAD copies the keys stored
  for them (same encrypted format, same Windows user) and says so in the panel.

Keys are stored DPAPI-encrypted for the current Windows user in `%APPDATA%\KiGAD\config.json`
(`apiKeyEnc` / `openaiApiKeyEnc`, plus `provider`, `openaiModel`, `openaiBaseUrl`), never in plain text.
Pasted keys are cleaned of quotes, spaces and invisible characters, and **Test** shows what the server
actually answered. With the field empty, **Test** checks the key that is already stored.

**Anthropic keys and workspaces.** A key created for one workspace just works. Personal and service-account
keys that are *not* scoped to a single workspace are rejected with HTTP 400 ("This API key is not scoped to a
workspace…") unless every request names the workspace: put its ID (Claude Console → Settings → Workspaces,
column *ID*, `wrkspc_…`) into the **Workspace ID** field of Settings — or `install.ps1 -WorkspaceId`,
or the `ANTHROPIC_WORKSPACE_ID` environment variable. It is stored as `workspaceId` and sent as the
`anthropic-workspace-id` header. If the key is allowed to list workspaces, the dialog fills the field in itself.

Anthropic specifics handled for you: adaptive thinking with the effort level you pick (models that do not
take those parameters, like Haiku 4.5, get a plain request), streaming, and the server-side **refusal
fallback** — if a safety classifier declines a request on a model that has them, Anthropic re-runs it on the
substitute model it recommends instead of refusing (switch it off in Settings).

## Claude Code and other MCP clients

KiGAD exposes the chat tools plus `save_board` to compatible local MCP clients. The
PCB and live schematic listeners have separate switches and ports.

1. **Settings → Local MCP server** (or `"mcp": true` in `config.json`), save. `kigad.log` records
   `MCP server listening on http://127.0.0.1:7713/mcp`.
2. Open **MCP connection** for the URL. Use `mcpToken` from `config.json` as the bearer
   token. For Claude Code, the dialog offers a copyable setup command.
   ```
   claude mcp add --transport http kigad http://127.0.0.1:7713/mcp --header "Authorization: Bearer <token>"
   ```
   Paste it into a terminal once (`-s user` makes it available in every folder). `claude mcp remove kigad`
   undoes it.
3. In Claude Code, `/mcp` shows `kigad` connected. Ask for things like *"place the decoupling capacitors next
   to their pins and route VCC"* or *"run DRC on the board open in KiCad and fix the clearance errors"*. The
   tools act on the board that is **open** in the PCB editor.

### Following agent activity

Each authenticated MCP initialization gets a colored **Connected** badge before any tool
runs. Use a distinct `agent_name` on each call when several agents share one connection.
An agent can also supply `X-KiGAD-Agent`. Names are display labels. Check the actual
change in the approval dialog. Connection notices last up to two minutes, results 12 seconds.
The badges appear while the editor is in the foreground. Chat can stay closed.

**Settings → Visual editing** is on by default for both editors. Turn it off to restore
ordinary batch execution. The shared setting is `visualEditing`. Existing clients receive
guidance with tool results. The board and schematic listeners remain independently opt-in.

- Footprint and track queries briefly highlight inspected items. Use `offset` and
  `next_offset` to page through `list_footprints` and `get_tracks` in groups of up to 48.
- `place_footprints`, `add_tracks`, `delete_tracks` and `delete_items` accept up to 48
  visual steps per request. A track polyline is split into segments. One approval covers
  the request. Completed changes remain after interruption and can take multiple Undos.
- Other tasks such as autorouting, scripts, disk edits and zone fills keep their own
  execution rules. The [live schematic](docs/schematic-live.md#local-schematic-mcp-server)
  shows a sheet preview and preserves the native transaction for dependent operations.
- Up to eight requests can be outstanding, with one active at a time. Waiting requests
  expire after ten seconds. Check `get_context` after switching documents. A chat turn
  excludes MCP tools and vice versa.

The server accepts Streamable HTTP on loopback with a bearer token. It rejects browser
Origin headers. Session-aware clients return the `Mcp-Session-Id` header and can use
DELETE to disconnect. Stateless calls still work. `kigad/status` reports activity and
visual mode. Change the PCB port with `mcpPort` in `config.json`.

## Memory and chat history## Memory and chat history

**Memory** lists and deletes notes. Files live in `%APPDATA%\KiGAD\memory\` (`user.json`,
`boards\<key>.json`). The model decides what to save; you can also just tell it "remember that …" or
"forget that …".

Transcripts are saved per board in `%APPDATA%\KiGAD\history\` (last 40 lines restored when the panel opens; a
short excerpt is given to the model for continuity). Recycling: 400 entries / 400 KB per file, files idle for
180 days deleted, folder capped at 25 MB. **Memory → Clear chat history** deletes the current board's file.

## Privacy

The AI provider you configure receives your prompts and attachments,
the board snapshot, the schematic data and images the model asks for, tool results. Config, keys, memory,
history, the usage totals, schematic backups (`backups\`) and the pictures shown in the chat (`images\`, the
newest 150) stay in `%APPDATA%\KiGAD\`. `kigad.log` in that folder records errors.

Anonymous telemetry is on by default. Clear **Collect anonymous usage data** in PCB or schematic Settings to opt out. When enabled, the plugin sends sessions, turn duration, model and token counts, tool names and outcomes, and error classes under a random plugin-specific ID to the [family dashboard](https://autocad.dobrovolskiy.com/). Offline reports are retried on the next event or launch. An interrupted turn is classified as a process exit or an orderly quit. Disabling collection clears pending reports. Prompts, provider replies, tool arguments, paths, designs and keys stay outside these reports.

## Layout

```
kigad/plugin.py      KiCad action plugin (toolbar button) + Committer: board edits as undo steps
kigad/ui.py          wxPython chat panel, settings (incl. API key) / MCP / memory / confirm dialogs, worker thread
kigad/mcp.py         local MCP server (Streamable HTTP on http.server, loopback + bearer token) for compatible clients
kigad/agent.py       tool-use loop, one conversation per board, prompt caching, append-only history
kigad/client.py      raw HTTP clients: Anthropic Messages (streaming) and OpenAI-compatible (stdlib only)
kigad/tools.py       tool schemas + executors (run on the GUI thread)
kigad/context.py     board snapshot and detail readers (footprints, pads, nets, ratsnest, rules)
kigad/schematic.py   schematic through kicad-cli: netlist parser, parity check, sheet plots
kigad/schedit.py     schematic editing on disk: sheets as trees, planned edits, backups, KiCad-verified, ERC
kigad/symlibs.py     symbol libraries: sym-lib-table, search, definitions with inheritance resolved, pins
kigad/render.py      board picture for the model (Pillow)
kigad/router.py      grid autorouter (numpy)
kigad/libs.py        footprint libraries: fp-lib-table resolution, search, load
kigad/memory.py      persistent notes (user + per board)       kigad/history.py   chat transcripts
kigad/config.py      config.json, DPAPI-encrypted keys         kigad/metrics.py   tokens, prices, usage totals
kigad/markdown.py    Markdown -> wx.html                       kigad/sexpr.py     S-expression reader / writer
install.ps1          install / key management                  make_pcm.ps1       PCM package
tests/               offline unit tests, headless tool tests, in-editor self-tests
```

The plugin uses raw HTTP (urllib) instead of the `anthropic` SDK on purpose, like FreeGAD: KiCad ships its own
embedded Python and pip-installing into it is fragile. It needs nothing beyond what KiCad bundles (wxPython,
Pillow, numpy).

Three KiCad facts the code is built around (all found the hard way, see `tools.remove_item`,
`plugin.Committer` and `symlibs.transform`):

- KiCad records undo only around a plugin's `Run()`. The chat edits the board long after `Run()` returned, so
  each edit is handed to the plugin and the plugin's own menu command is fired — KiCad then runs the edit
  inside its normal snapshot / undo bookkeeping.
- Inside such an edit items must be *detached* (`RemoveNative`), never deleted (the editor crashes); outside
  it they must be deleted by KiCad (`Delete`), never `Remove`d (the Python bindings get corrupted when the
  orphan is garbage-collected). `run_python` patches both calls so a script cannot pick the wrong one.
- A schematic symbol is rotated first and mirrored afterwards, a schematic stores its own flattened copy of
  every library symbol (derived symbols merged with their parents), and `kicad-cli sch upgrade --force`
  re-saves a hand-written sheet in canonical form — which is what makes file-level schematic editing safe.

## Tests

On Windows with KiCad 10 configured, run `python tools/smoke_pcb_visual.py` after building
the PCM ZIP. It loads the packaged plugin in a hidden editor with a temporary profile and
a copy of the bundled pic_programmer board. It checks agent presence, footprint highlights
and two separate routing steps with native Undo. It prints the temporary directory for inspection.

```
python tests\test_core.py                                              # offline unit tests, any Python
"%ProgramFiles%\KiCad\10.0\bin\python.exe" tests\smoke_tools.py <copy>.kicad_pcb   # every tool, headless:
                                                                       #   empties the board and designs it again
"%ProgramFiles%\KiCad\10.0\bin\python.exe" tests\smoke_schematic.py                # schematic drawn from nothing in a
                                                                       #   scratch folder: netlist, ERC, undo, sync to PCB
"%ProgramFiles%\KiCad\10.0\bin\python.exe" tests\smoke_ui.py <copy>.kicad_pcb      # chat panel with a scripted model
"%ProgramFiles%\KiCad\10.0\bin\python.exe" tests\smoke_mcp.py <copy>.kicad_pcb     # MCP server over HTTP on a real board,
                                                                       #   Settings / MCP dialogs built
"%ProgramFiles%\KiCad\10.0\bin\python.exe" tests\live_api.py <copy>.kicad_pcb      # one real, cheap API turn
set KIGAD_SELFTEST=tests\gui_selftest.py & pcbnew.exe <copy>.kicad_pcb # inside the editor: docking, undo, DRC
                                                                       #   (also gui_design.py, gui_chat.py)
```

Run them on a **copy** of a project (KiCad's `share\kicad\demos\pic_programmer` is a good one) and set
`KIGAD_HOME` to a scratch folder to keep them away from your real config.

## Troubleshooting

- *No KiGAD button* — the plugin folder must be `Documents\KiCad\<version>\scripting\plugins\kigad\__init__.py`;
  check **Preferences → PCB Editor → Plugins** and `%APPDATA%\KiGAD\kigad.log`.
- *"No API key set"* — **Settings**, paste the key, Save.
- *Key test fails with "not tied to one workspace"* — enter the **Workspace ID** in Settings (see *API key
  and provider*), or create the key for a specific workspace.
- *"No schematic found next to the board"* — the board must be saved in a project folder that has
  `<name>.kicad_sch` with the same name.
- *Library footprint not found during sync* — the footprint named in the schematic is not in the global or
  project footprint library table; assign a valid footprint in the schematic.
- *The schematic editor still shows the old circuit* — schematic edits are made in the files: **File → Revert**
  in the Schematic Editor (see *Working with the schematic*).
- Board edits the assistant made can be undone with normal **Undo** (visual editing may require several steps); schematic
  edits with "undo the last schematic change".

## License

AGPL-3.0-or-later. Copyright (C) 2026 Dmitriy Dobrovolskiy. See `LICENSE`; every source file carries an SPDX header.

## Shared development

Consult the [GAD runtime and synchronization workflow](../GAD/README.md) when changing providers, telemetry or another reusable controller.

## Checking the model in Settings

Use **Test** to check the selected provider and model against its catalog. This sends no chat prompt and cannot confirm generation credits. A private endpoint may hide its catalog or use a model alias. Verify the destination before sending a saved key.

The client can retry a short rate limit or service overload once. It does not replay a partially received stream. With usage reporting enabled, diagnostics include the endpoint category, retry count, failure stage and failed request duration. These fields exclude keys, endpoint URLs and message text.
