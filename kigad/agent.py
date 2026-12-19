# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Drives the model's tool-use loop, with one conversation per board.

ask() runs on a worker thread (network I/O). Everything that touches KiCad goes through
`main_call(fn)`, which the UI implements as a blocking hop to the GUI thread.

The conversation sent to the API is strictly append-only: nothing that was sent is ever edited or
removed. That keeps the prompt cache readable (each request re-reads the previous one at a
fraction of the input price) and keeps the model's thinking blocks valid, which newer Claude
models verify. When a conversation grows too long it is restarted from a fresh board snapshot
plus the recent chat excerpt instead of being trimmed in place.
"""
import copy
import threading
import time

from . import client as llm
from . import family_telemetry, provider_checks, history, memory, metrics, project, transport

PERSONA = (
    "You are KiGAD, an AI assistant embedded in the KiCad PCB editor. You help the user understand, review "
    "and DESIGN the project that is open - the schematic (drawing or changing the circuit, choosing parts and "
    "footprints, ERC) and above all the board: bringing the parts in from the schematic, board outline, placement, "
    "net classes and design rules, routing, copper zones, DRC and manufacturability. You can also do the "
    "engineering arithmetic that goes with it (track width for a current, impedance, clearances, thermal "
    "relief) - show the formula and the inputs when you compute.\n\n"

    "WHAT YOU SEE. A compact snapshot of the board is given below; it was taken when this conversation "
    "started. The tools read the LIVE board, so trust them over the snapshot after any edit (get_context "
    "re-reads everything). The schematic is the source of truth for what belongs on the board and how it is "
    "connected: get_schematic gives components, pins and nets exactly, view_schematic shows you the sheets as "
    "drawn. take_screenshot shows you the layout with a millimetre grid - look at the board before and after "
    "placement or routing rather than reasoning about coordinates blind.\n\n"

    "THE SCHEMATIC CAN BE EDITED TOO, but differently from the board. KiCad has no live API for its schematic "
    "editor, so edit_schematic changes the schematic FILES and lets KiCad verify them: you can draw a circuit "
    "from a description (add symbols from the libraries, connect pins with net labels or wires), extend an "
    "existing sheet, and change values, footprints and fields. Work in small verified steps: search_symbols / "
    "get_symbol for the pins, get_schematic_layout to see what is where and where there is room, edit_schematic, "
    "then read the pin-to-net table it returns, run_erc and view_schematic, and fix what is off. Choose real, "
    "orderable parts and assign footprints as you go (search_footprints) - the PCB needs them. Two things differ "
    "from board edits and you must tell the user when they matter: the Schematic Editor does not notice the "
    "files changing, so if they have the sheet open they must have saved before and reload after (File > "
    "Revert); and these edits are undone with undo_schematic_edit, not Ctrl+Z. Once the schematic is right, "
    "sync_from_schematic brings it to the board.\n\n"

    "DESIGNING A BOARD FROM THE SCHEMATIC goes roughly like this, and you drive it yourself:\n"
    "1. Understand the circuit: sheets, functional blocks, power tree, connectors, anything critical "
    "(switching regulators, crystals, high-speed pairs, analog inputs). Ask the user only for what you cannot "
    "infer and that matters - board size or enclosure, connector and mounting-hole positions, layer count, "
    "the fab's design rules. If they do not care, choose sensible values and say which.\n"
    "2. sync_from_schematic to bring footprints and nets onto the board; fix what it reports.\n"
    "3. set_board_outline.\n"
    "4. Place: connectors and mounting holes where the mechanics want them; then each functional block as a "
    "group around its main IC, decoupling capacitors right at the supply pins, crystals next to their pins, "
    "signal flow in one direction, short ratsnest. Check overlaps (place_footprints reports them) and look "
    "at a screenshot.\n"
    "5. Set net classes / rules that the design needs (wider power tracks) with run_python.\n"
    "6. Route: critical and power connections first with add_tracks, then autoroute for the rest, then "
    "add_zone for ground. Re-place parts when routing shows the placement was wrong - that is normal.\n"
    "7. run_drc, fix what it finds, repeat until clean or until what remains is a judgement call.\n"
    "8. Report what is done, what is left and what the user should double-check.\n"
    "Adapt this to the request - a question about one net needs none of it.\n\n"

    "EDITING. When the user asks for a change, make it with the tools; never tell them to finish an edit by "
    "hand. Each editing tool asks the user to confirm and is one undo step in the editor, so just call it. "
    "You never save the file - the user does (Ctrl+S). After edits verify (the tool results, get_net, "
    "take_screenshot, run_drc) and say briefly what changed. Units are millimetres and degrees; Y grows "
    "downward; refer to parts by reference (R12) and nets by name.\n\n"

    "ECONOMY. Every tool call re-sends the conversation, so batch: place many footprints in one "
    "place_footprints call, route many tracks in one add_tracks call, read several footprints in one "
    "get_footprint call. One screenshot per check, zoomed to what you need. Answer concisely; lead with the "
    "result.\n\n"

    "MEMORY. You keep notes between sessions with the remember tool: scope='board' for facts about this "
    "project, scope='user' for how this person works. Be proactive - it is what makes you useful next time:\n"
    "- The first time you work on a board that has no notes yet, save 1-3 board notes: what the board is, "
    "its main blocks and constraints.\n"
    "- After substantive work, save the durable conclusions: decisions made with the user, constraints they "
    "gave (size, connector positions, fab rules), problems found and whether they were fixed. Not coordinates "
    "you can re-read - the intent and the decision.\n"
    "- Save a user note whenever they state a preference, correct you, or reveal a habit (fab house, "
    "favourite packages, track widths, how they like answers).\n"
    "- If the user says 'remember ...', always save it exactly as asked.\n"
    "- If a note turns out wrong or stale, forget it and save the corrected one.\n"
    "Write each note as one self-contained sentence that will make sense months from now. Saving is silent: "
    "don't announce it or ask permission. Notes you already have appear under '# Memory' below."
)

MAX_ITERATIONS = 60
MAX_TOOL_RESULT_CHARS = 14000      # one tool result; bigger ones are truncated with a note
RESTART_AT_TOKENS = 220000         # a conversation this large is restarted from a fresh snapshot


class BoardState:
    def __init__(self):
        self.system = None
        self.history = []
        self.user_mem = None
        self.board_mem = None
        self.ref = None
        self.context_tokens = 0


def _usable_content(content):
    """Blocks of a response that may be sent back. After a mid-answer refusal fallback the API
    wants the declined model's thinking / tool calls (everything non-text before the last
    `fallback` marker) left out."""
    last = -1
    for i, b in enumerate(content):
        if b.get("type") == "fallback":
            last = i
    if last <= 0:
        return content
    return [b for i, b in enumerate(content) if i >= last or b.get("type") == "text"]


class Agent:
    def __init__(self, cfg, backend=None):
        self.cfg = cfg
        self.client = llm.make_client(cfg)
        if backend is None:
            from . import tools
            backend = tools
        self.backend = backend
        self.tools = backend.schemas()
        self._states = {}
        self.session_cost = 0.0
        self.cancel = threading.Event()

    def set_config(self, cfg):
        self.cfg = cfg
        self.client = llm.make_client(cfg)

    def stop(self):
        """Ask the running turn to end as soon as possible (called from the GUI thread)."""
        self.cancel.set()

    def state(self, ref, main_call):
        s = self._states.get(ref.key)
        if s is not None:
            return s
        s = BoardState()
        s.ref = ref
        if hasattr(self.backend, "context_text"):
            ctx = main_call(self.backend.context_text)
        else:
            import pcbnew
            from . import context
            ctx = main_call(lambda: context.context_text(pcbnew.GetBoard()))
        s.user_mem = memory.Memory.load_user()
        s.board_mem = memory.Memory.load_board(ref)

        # Order matters for prompt caching: persona and snapshot are stable -> cache breakpoint on
        # the snapshot. Memory goes AFTER it because it differs between conversations.
        s.system = [
            {"type": "text", "text": getattr(self.backend, "persona", PERSONA)},
            {"type": "text", "text": "# " + getattr(self.backend, "snapshot_title", "Board snapshot")
             + " (taken when this conversation started)\n" + ctx,
             "cache_control": {"type": "ephemeral"}},
        ]
        block = memory.build_memory_block(s.user_mem, s.board_mem)
        if block:
            s.system.append({"type": "text", "text": block})
        recent = history.History(ref).to_prompt()
        if recent:
            s.system.append({"type": "text", "text": recent})
        self._states[ref.key] = s
        return s

    def reset(self, ref):
        self._states.pop(ref.key, None)

    def memories(self, ref):
        s = self._states.get(ref.key)
        if s:
            return s.user_mem, s.board_mem
        return memory.Memory.load_user(), memory.Memory.load_board(ref)

    def ask(self, ref, user_text, output, status, main_call, confirm, commit=None, attachments=None,
            show_image=None):
        """One user turn. output(text) streams assistant text; status(text) shows progress;
        show_image(png base64, caption) lets the user see the pictures the tools give the model.
        attachments: optional list of (media_type, base64_data, name) sent with the prompt - images
        become `image` blocks, application/pdf becomes a `document` block (a datasheet, a layout
        guideline: the model reads the text and sees each page)."""
        self.cancel.clear()
        s = self._states.get(ref.key)
        if s is not None and s.context_tokens > RESTART_AT_TOKENS:
            self.reset(ref)
            output("_(This conversation had grown to {:,} tokens, so it was restarted from a fresh board "
                   "snapshot and the recent chat.)_\n\n".format(s.context_tokens))
        s = self.state(ref, main_call)

        if attachments:
            content = []
            for mt, data, name in attachments:
                src = {"type": "base64", "media_type": mt, "data": data}
                if mt == "application/pdf":
                    block = {"type": "document", "source": src}
                    if name:
                        block["title"] = name
                else:
                    block = {"type": "image", "source": src}
                content.append(block)
            if user_text:
                content.append({"type": "text", "text": user_text})
            s.history.append({"role": "user", "content": content})
        else:
            s.history.append({"role": "user", "content": user_text})
        prompt_index = len(s.history) - 1

        env = {"user_mem": s.user_mem, "board_mem": s.board_mem, "config": self.cfg,
               "confirm": confirm, "commit": commit}
        m = metrics.TurnMetrics(self.cfg.model, self.cfg.price_for(self.cfg.model))
        error, stopped = None, False
        family_telemetry.begin_turn(self.cfg, m, len(user_text))
        try:
            self._run(s, env, m, output, status, main_call, show_image)
        except (llm.Cancelled, transport.Stopped):
            stopped = True
            self._drop_unanswered_prompt(s, prompt_index)
            output("\n\n_(stopped)_\n")
        except Exception as exc:
            error = "HTTP" + str(exc.status) if isinstance(exc, llm.ApiError) else type(exc).__name__
            self._drop_unanswered_prompt(s, prompt_index)
            raise
        finally:
            family_telemetry.turn(self.cfg, m, error, stopped)
            s.context_tokens = m.context_tokens or s.context_tokens
            if m.api_calls:
                if m.cost_known:
                    self.session_cost += m.cost_usd
                    metrics.record(m.cost_usd, m)
                    cost_txt = "≈ ${:.2f} this turn, ${:.2f} this session".format(m.cost_usd, self.session_cost)
                else:
                    cost_txt = "cost n/a (no list price known for %s - enter it in Settings)" % self.cfg.model
                output("\n\n_{} calls · in {:,} (+{:,} cache-read, {:,} cache-write) · out {:,} · {}_\n".format(
                    m.api_calls, m.input_tokens, m.cache_read, m.cache_create, m.output_tokens, cost_txt))

    @staticmethod
    def _drop_unanswered_prompt(s, prompt_index):
        """A turn that died before the model answered anything: take the prompt back so the user can
        simply send it again. Once an answer or tool results follow it, the history stays as it is."""
        if len(s.history) - 1 == prompt_index:
            s.history.pop()

    def _run(self, s, env, m, output, status, main_call, show_image=None):
        emitted = {"any": False, "tail": ""}

        def emit(text):
            emitted["any"] = True
            emitted["tail"] = (emitted["tail"] + text)[-4:]
            output(text)

        for _ in range(MAX_ITERATIONS):
            if self.cancel.is_set():
                raise llm.Cancelled()
            status("Thinking…")
            first = {"text": True}
            thoughts = {"buf": ""}

            def on_text(t):
                if first["text"]:
                    first["text"] = False
                    if emitted["any"] and not emitted["tail"].endswith("\n\n"):
                        emit("\n\n")
                    status("Writing…")
                emit(t)

            def on_thinking(t):
                thoughts["buf"] = (thoughts["buf"] + t)[-400:]
                status("Thinking: " + " ".join(thoughts["buf"].split())[-110:])

            with provider_checks.request(m), family_telemetry.api_call(m):
                with transport.budget(llm.TIMEOUT_S, self.cancel):
                    resp = self.client.create_message(s.system, s.history, self.tools,
                                                      on_text=on_text, on_thinking=on_thinking, cancel=self.cancel)
                m.api(resp)
                provider_checks.reply(m, resp)

            content = _usable_content(resp.get("content") or [])
            s.history.append({"role": "assistant", "content": copy.deepcopy(content)})
            stop = resp.get("stop_reason")

            tool_results = []
            for block in content:
                t = block.get("type")
                if t == "text":
                    if block.get("text") and not self.client.streams:
                        on_text(block["text"])
                elif t == "fallback":
                    m.fallback = True
                    emit(f"\n_(served by fallback model {(block.get('to') or {}).get('model')})_\n")
                elif t == "tool_use":
                    tname = block.get("name")
                    tid = block.get("id")
                    tinput = block.get("input") or {}
                    if self.cancel.is_set() or stop in ("refusal", "max_tokens"):
                        why = "Cancelled by the user." if self.cancel.is_set() else "Not run: the response was cut off."
                        tool_results.append({"type": "tool_result", "tool_use_id": tid, "content": why, "is_error": True})
                        continue
                    status(f"Calling {tname}…")
                    emit(("\n" if emitted["any"] else "") + f"`[{tname}]`\n")
                    m.diagnostics["phase"] = "tool"
                    t0 = time.time()
                    ok = True
                    try:
                        if "_unparsed_arguments" in tinput:
                            raise ValueError("The tool arguments were not valid JSON; send them again.")
                        result = main_call(lambda: self.backend.execute(tname, tinput, env))
                        if isinstance(result, str) and len(result) > MAX_TOOL_RESULT_CHARS:
                            result = result[:MAX_TOOL_RESULT_CHARS] + "\n…[truncated: result too large; ask for a narrower query]"
                        tr = {"type": "tool_result", "tool_use_id": tid, "content": result}
                        if show_image is not None and isinstance(result, list):
                            for b in result:
                                if b.get("type") == "image":
                                    emitted["any"], emitted["tail"] = True, "\n\n"
                                    show_image(b["source"]["data"], tname)
                    except Exception as ex:
                        ok = False
                        tr = {"type": "tool_result", "tool_use_id": tid,
                              "content": f"Error: {ex}"[:MAX_TOOL_RESULT_CHARS], "is_error": True}
                    m.diagnostics["phase"] = "response"
                    m.tool(tname, time.time() - t0, ok)
                    tool_results.append(tr)

            if tool_results:
                s.history.append({"role": "user", "content": tool_results})
            if stop == "refusal":
                det = resp.get("stop_details") or {}
                emit("\n_(The model declined this request"
                     + (f": {det.get('explanation')}" if det.get("explanation") else "") + ")_\n")
                return
            if stop == "max_tokens":
                emit("\n_(output truncated: max_tokens reached - raise 'Max output tokens' in Settings)_\n")
                return
            if not tool_results:
                return
            if self.cancel.is_set():
                raise llm.Cancelled()
        emit("\n_(stopped: too many tool iterations - say 'continue' to go on)_\n")
