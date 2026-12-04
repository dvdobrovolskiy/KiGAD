# SPDX-License-Identifier: AGPL-3.0-or-later
"""MCP adapter for one schematic plugin process, using the chat's live backend."""
from types import SimpleNamespace

from . import mcp
from .schematic_tools import PERSONA

INSTRUCTIONS = PERSONA + """
Start with get_context, then get_schematic_layout. This endpoint belongs to the
sheet selected on the first read or by reconnect_current_sheet. It never edits files on disk
and does not expose PCB tools. Edits require user approval unless auto-approve
is enabled. Calls are refused while chat is busy. Save and undo in KiCad.
If the user navigates to another sheet, call reconnect_current_sheet and read its
new context before editing. The background server runs without an assistant window.
"""


def settings(cfg):
    return SimpleNamespace(mcp=cfg.schematic_mcp, mcp_port=cfg.schematic_mcp_port,
                           mcp_token=cfg.mcp_token)


def attach(backend, env_factory):
    """Install the schematic backend without importing pcbnew or the PCB UI.

    IPC runs on a serialized request worker; only confirmation dialogs are
    marshalled to wx by env_factory's confirm callback.
    """
    tools = [mcp._to_mcp(t) for t in backend.schemas()]
    tools.insert(0, {"name": "get_context", "description": "Read the connected live schematic and its capabilities.",
                     "inputSchema": {"type": "object", "properties": {}},
                     "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}})
    tools.append({"name": "reconnect_current_sheet",
                  "description": "Explicitly connect to the currently displayed schematic and return its context. Read before editing; does not change the document.",
                  "inputSchema": {"type": "object", "properties": {}},
                  "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}})

    def execute(name, args):
        try:
            if name == "reconnect_current_sheet":
                backend.reconnect()
                name = "get_context"
            result = (backend.context_text() if name == "get_context"
                      else backend.execute(name, args, env_factory()))
            text = str(result or "")
            return mcp._text(mcp._clip(text)), text.startswith(("Error", "User declined"))
        except Exception as error:
            return mcp._text("Error: " + str(error)), True

    mcp.init(tool_list=tools, executor=execute, instructions=INSTRUCTIONS,
             server_name="kigad-schematic")
