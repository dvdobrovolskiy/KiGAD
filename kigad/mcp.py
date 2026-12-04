# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Local MCP server: lets Claude Code (or any MCP client) drive the running KiCad PCB editor through the
same tools the chat uses, plus save_board. Speaks the Streamable HTTP transport (JSON-RPC 2.0 over POST,
plain JSON replies, no sessions) on 127.0.0.1 only, behind a bearer token that lives in config.json. One
tool call runs at a time, always on the GUI thread and - for board edits - inside the same undo step
mechanism as the chat; the write tools still show the confirmation dialog unless auto-approve is on.
Stdlib only (http.server), like the rest of the plugin. Same server as FreeGAD's and AutoGAD's; KiGAD
listens on port 7713 so all three CADs can run together.

Register once (the Claude Code button in the panel shows and copies this line):
  claude mcp add --transport http kigad http://127.0.0.1:7713/mcp --header "Authorization: Bearer ..."
"""
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as config_mod
from . import log

PROTOCOL_VERSION = "2025-06-18"
ENDPOINT = "/mcp"
SERVER_NAME = "kigad"
MAX_BODY = 16 * 1024 * 1024
MAX_RESULT_CHARS = 60000          # one tool result handed to the client
IO_TIMEOUT_S = 30                 # reading a request; the tool call itself may wait for the user

READ_ONLY_TOOLS = {"get_context", "list_footprints", "get_footprint", "list_nets", "get_net", "get_unrouted",
                   "get_tracks", "get_zones", "get_graphics", "get_design_rules", "get_selection", "get_schematic",
                   "view_schematic", "compare_with_schematic", "get_schematic_layout", "search_symbols", "get_symbol",
                   "run_erc", "search_footprints", "get_library_footprint", "take_screenshot", "run_drc"}

INSTRUCTIONS = (
    "These tools act on the board that is OPEN in the running KiCad PCB editor, through the live board, and on "
    "the schematic files of its project. Start with get_context for the board (layers, outline, footprints, nets, "
    "rules) and get_schematic for the circuit. Units are millimetres and degrees, Y grows downward. Tools that "
    "change the board (sync_from_schematic, place_footprints, set_board_outline, add_tracks, autoroute, add_zone, "
    "delete_*, run_python, edit_schematic, save_board, ...) show the user a confirmation dialog inside KiCad unless "
    "auto-approve is on; a declined call returns 'User declined'. Board edits are single undo steps in the editor; "
    "schematic edits change the files (the user reloads the sheet with File > Revert). Only one call runs at a "
    "time, and calls are refused while the user is chatting with KiGAD in KiCad. Verify with take_screenshot, "
    "get_net and run_drc. The board is not saved unless you call save_board."
)

_server = None
_thread = None
_port = 0
_token = ""
_tools = None
_executor = None             # callable(name, args) -> (mcp content list, is_error); default: execute()
_last_error = None
_main_call = None            # callable(fn) that runs fn on the GUI thread and returns its result
_env_factory = None          # callable() -> env dict for tools.execute
_instructions = INSTRUCTIONS
_server_name = SERVER_NAME
_gate = threading.Lock()     # one tool call at a time
_in_flight = 0
_in_flight_lock = threading.Lock()
chat_busy = False            # set by the chat while a turn runs: tool calls from outside are refused meanwhile


def running():
    return _server is not None


def port():
    return _port if running() else 0


def last_error():
    """Why the last start failed (port busy, ...), or None."""
    return _last_error


def call_in_flight():
    """True while a tool call from a client is executing (the chat waits for it)."""
    with _in_flight_lock:
        return _in_flight > 0


def url(cfg=None):
    p = cfg.mcp_port if cfg is not None else (_port or config_mod.DEFAULT_MCP_PORT)
    return "http://127.0.0.1:%d%s" % (p, ENDPOINT)


def register_command(cfg):
    """The line to paste into a terminal once; the token is the only secret."""
    return ('claude mcp add --transport http %s %s --header "Authorization: Bearer %s"'
            % (_server_name, url(cfg), cfg.mcp_token))


def status_text(cfg):
    if running():
        return "running on " + url()
    if cfg.mcp:
        return "enabled but NOT running: " + (_last_error or "unknown error")
    return "off - enable it in Settings"


def init(main_call=None, env_factory=None, tool_list=None, executor=None,
         instructions=INSTRUCTIONS, server_name=SERVER_NAME):
    """Called once from the GUI thread before start: how to reach that thread and how to build a tool
    environment. Without a bridge (tests) tools run on the socket thread."""
    global _main_call, _env_factory, _tools, _executor, _instructions, _server_name
    _main_call = main_call
    _env_factory = env_factory
    _tools = tool_list
    _executor = executor
    _instructions = instructions
    _server_name = server_name


def apply(cfg):
    """Start, stop or restart to match the saved settings."""
    if cfg is None:
        return
    if not cfg.mcp:
        stop()
        return
    if running() and _port == cfg.mcp_port and _token == cfg.mcp_token:
        return
    stop()
    start(cfg.mcp_port, cfg.mcp_token)


def start(port_, token, tool_list=None, executor=None):
    """tool_list / executor: the tests hand in a fake tool set; the plugin uses the real one."""
    global _server, _thread, _port, _token, _tools, _executor, _last_error
    if running():
        return True
    _last_error = None
    if not token:
        _last_error = "no token in config.json"
        return False
    try:
        # a restart (apply after a settings change) keeps the tool set it was started with
        _tools = tool_list if tool_list is not None else (_tools or build_tools())
        _executor = executor or _executor or execute
        _token = token
        srv = ThreadingHTTPServer(("127.0.0.1", int(port_)), _Handler)
        srv.daemon_threads = True
    except OSError as ex:
        _last_error = "port %s is busy (%s)" % (port_, ex)
        log.write("MCP server could not start: " + _last_error)
        return False
    except Exception as ex:
        _last_error = str(ex)
        log.write("MCP server could not start: " + _last_error)
        return False
    _server = srv
    _port = srv.server_address[1]
    _thread = threading.Thread(target=srv.serve_forever, name="KiGAD-MCP", daemon=True)
    _thread.start()
    log.write("MCP server listening on %s" % url())
    return True


def stop():
    global _server, _thread, _port
    srv = _server
    if srv is None:
        return
    _server = None
    _port = 0
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
    _thread = None


# ---------------------------------------------------------------- tool list

def build_tools():
    from . import tools
    arr = [_to_mcp(t) for t in tools.schemas()]
    arr.append(_to_mcp(tools._tool(
        "save_board",
        "Save the open board to its .kicad_pcb file (no path = save in place). The chat never saves; from outside "
        "KiCad this is how a finished design is written to disk. Asks the user to confirm.",
        [("path", "string", "Optional full path ending in .kicad_pcb. Omit to save the board under its own name.")])))
    return arr


def _to_mcp(t):
    """Anthropic tool schema -> MCP tool description (same JSON Schema, different key, plus hints)."""
    name = t.get("name")
    ro = name in READ_ONLY_TOOLS
    return {"name": name, "description": t.get("description") or "",
            "inputSchema": t.get("input_schema") or {"type": "object"},
            "annotations": {"readOnlyHint": ro, "destructiveHint": not ro, "openWorldHint": False}}


def _known(name):
    return any(t["name"] == name for t in (_tools or []))


# ---------------------------------------------------------------- execution (GUI thread)

def _default_env():
    """Tool environment shared with the chat: the same memory stores, confirmation dialog and undo-step runner."""
    from . import plugin, ui
    agent = ui.get_agent()
    ref = ui.current_ref()
    user_mem, board_mem = agent.memories(ref)
    committer = ui._committer or plugin.committer
    return {"user_mem": user_mem, "board_mem": board_mem, "config": agent.cfg,
            "confirm": ui.confirm_dialog, "commit": committer.run}


def execute(name, inp):
    """Run one tool on the current thread (the caller hops to the GUI thread). Returns (content, is_error)
    with `content` in the MCP shape."""
    try:
        import pcbnew
        from . import tools
        if pcbnew.GetBoard() is None:
            return _text("Error: no board is open in the KiCad PCB editor."), True
        env = (_env_factory or _default_env)()
        if name == "save_board":
            result = _save_board(env, inp)
        else:
            result = tools.execute(name, inp, env)
    except Exception as ex:
        return _text("Error: %s" % ex), True
    if isinstance(result, list):
        content = []
        for b in result:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                content.append({"type": "text", "text": _clip(b.get("text") or "")})
            elif b.get("type") == "image":
                src = b.get("source") or {}
                content.append({"type": "image", "data": src.get("data") or "",
                                "mimeType": src.get("media_type") or "image/png"})
        return (content or _text("")), False
    text = "" if result is None else str(result)
    return _text(_clip(text)), text.startswith("Error")


def _text(t):
    return [{"type": "text", "text": t}]


def _clip(text):
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + "\n…[truncated: result too large; ask for a narrower query]"
    return text


def _save_board(env, inp):
    import pcbnew
    from . import tools
    board = pcbnew.GetBoard()
    path = str(inp.get("path") or "").strip()
    if not path:
        path = board.GetFileName() or ""
        if not path:
            return "Error: this board has never been saved - pass a path ending in .kicad_pcb."
    path = os.path.abspath(path)
    if not path.lower().endswith(".kicad_pcb"):
        return "Error: the path must end in .kicad_pcb."
    what = path + ("\n(the file exists and will be overwritten)" if os.path.exists(path) else "")
    if not tools._confirm(env, "Save the board", what):
        return "User declined the save."
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pcbnew.SaveBoard(path, board)
    except Exception as ex:
        return "Error: %s" % ex
    return "Saved: " + path


def _run_on_main(fn):
    return _main_call(fn) if _main_call else fn()


def call_tool(name, args):
    """Execute one tool for a client: gate, busy check, GUI-thread hop, log. Returns the MCP result object."""
    global _in_flight
    with _in_flight_lock:
        if chat_busy:
            return {"content": _text("Error: KiGAD chat is busy - retry when that turn finishes."),
                    "isError": True}
        _in_flight += 1
    t0 = time.time()
    try:
        with _gate:
            if chat_busy:
                content, err = _text("Error: KiGAD chat is busy - retry later."), True
            else:
                content, err = _run_on_main(lambda: _executor(name, dict(args or {})))
    except Exception as ex:
        content, err = _text("Error: %s" % ex), True
    finally:
        with _in_flight_lock:
            _in_flight -= 1
    ms = int((time.time() - t0) * 1000)
    log.write("MCP: %s %s (%d ms)" % (name, "failed" if err else "ok", ms))
    out = {"content": content}
    if err:
        out["isError"] = True
    return out


# ---------------------------------------------------------------- JSON-RPC

def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def dispatch(msg):
    """One JSON-RPC request (not a notification) -> response object."""
    id_ = msg.get("id")
    method = msg.get("method")
    prm = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        from . import __version__
        return _result(id_, {"protocolVersion": PROTOCOL_VERSION,
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": "KiGAD" if _server_name == SERVER_NAME else _server_name,
                                            "version": __version__},
                             "instructions": _instructions})
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": _tools or []})
    if method == "tools/call":
        name = prm.get("name")
        if not isinstance(name, str) or not _known(name):
            return _error(id_, -32602, "unknown tool: %s" % name)
        args = prm.get("arguments") if isinstance(prm.get("arguments"), dict) else {}
        return _result(id_, call_tool(name, args))
    return _error(id_, -32601, "method not found: %s" % method)


def _authorized(header):
    if not header or not _token:
        return False
    prefix = "bearer "
    if not header[:len(prefix)].lower() == prefix:
        return False
    return hmac.compare_digest(header[len(prefix):].strip().encode("utf-8"), _token.encode("utf-8"))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = IO_TIMEOUT_S
    server_version = "KiGAD-MCP"
    sys_version = ""

    def log_message(self, fmt, *args):      # no access log on stderr
        pass

    def _reply(self, code, body="", ctype="text/plain", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        if data:
            self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)
        self.close_connection = True

    def _gatekeep(self):
        """Common checks; True when the request may proceed."""
        path = self.path.split("?")[0].rstrip("/")
        if path != ENDPOINT:
            self._reply(404, "KiGAD MCP server: the endpoint is " + ENDPOINT)
            return False
        # A browser page cannot reach this server: loopback plus a token, and no cross-origin requests at all.
        if self.headers.get("Origin") is not None:
            self._reply(403, "cross-origin requests are not accepted")
            return False
        if not _authorized(self.headers.get("Authorization")):
            self._reply(401, "missing or wrong bearer token (see the Claude Code button in the KiGAD panel)",
                        extra={"WWW-Authenticate": "Bearer"})
            return False
        return True

    def do_GET(self):
        if self._gatekeep():
            self._reply(405, "no server-initiated stream", extra={"Allow": "POST, DELETE"})

    def do_DELETE(self):
        if self._gatekeep():
            self._reply(200, "")                  # no sessions: nothing to end

    def do_POST(self):
        if not self._gatekeep():
            return
        body = self._read_body()
        if body is None:
            self._reply(400, "bad request")
            return
        try:
            node = json.loads(body.decode("utf-8"))
        except Exception as ex:
            self._reply(200, json.dumps(_error(None, -32700, "parse error: %s" % ex)), "application/json")
            return
        if not isinstance(node, dict):
            self._reply(200, json.dumps(_error(None, -32600,
                                               "batches are not supported" if isinstance(node, list) else "invalid request")),
                        "application/json")
            return
        if node.get("id") is None or node.get("method") is None:
            self._reply(202, "")                  # notifications and client responses get no body
            return
        try:
            resp = dispatch(node)
        except Exception as ex:
            resp = _error(node.get("id"), -32603, "internal error: %s" % ex)
        self._reply(200, json.dumps(resp, ensure_ascii=False), "application/json")

    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return self._read_chunked()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n < 0 or n > MAX_BODY:
            return None
        return self.rfile.read(n) if n else b""

    def _read_chunked(self):
        """Minimal chunked decoder (Node's fetch sends Content-Length, but a proxy might not)."""
        out = bytearray()
        while True:
            line = self.rfile.readline(1024)
            if not line:
                return None
            size = line.split(b";", 1)[0].strip()
            try:
                n = int(size, 16)
            except ValueError:
                return None
            if n == 0:
                while True:                        # trailers until the blank line
                    t = self.rfile.readline(1024)
                    if not t or t in (b"\r\n", b"\n"):
                        break
                return bytes(out)
            out += self.rfile.read(n)
            self.rfile.readline(1024)              # CRLF after the chunk
            if len(out) > MAX_BODY:
                return None
