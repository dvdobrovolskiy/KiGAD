# SPDX-License-Identifier: AGPL-3.0-or-later
"""Schematic-only tools, independent of pcbnew and the saved schematic files."""
import copy
import json
import os

from . import project, schedit, sexpr, symlibs
from .mcp_activity import LIMIT

PERSONA = """You are KiGAD, an assistant working in the live KiCad Schematic Editor.
Use the provided tools to inspect and edit the displayed sheet, including unsaved changes.
Edits appear immediately and each accepted batch is one native Ctrl+Z undo step.
Never tell the user to reload/revert the schematic. The user saves it themselves.
Read the layout before editing and inspect library pin definitions before connecting pins.
Coordinates are mm from the sheet's top left, Y down, on a 1.27 mm grid.
Only the displayed sheet is editable. Ask the user to navigate to another sheet if needed.
You cannot edit the PCB, create hierarchy, export netlists or run ERC with these tools.
Do not claim electrical validation: suggest KiCad's Inspect > Electrical Rules Checker.
"""


def _schema(name, description, properties, required=()):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": properties, "required": list(required)}}


def schemas():
    string = {"type": "string"}
    array = {"type": "array", "items": {"type": "object"}}
    strings = {"type": "array", "items": string}
    return [
        _schema("get_schematic_layout", "Read the live displayed sheet, symbols, labels and wires. "
                "Pass refs to include their pin positions.", {"refs": strings}),
        _schema("search_symbols", "Search project and global symbol libraries by name.",
                {"query": string, "library": string, "limit": {"type": "integer"}}, ["query"]),
        _schema("get_symbol", "Read a Library:Symbol definition and its pins before placing it.",
                {"symbol": string}, ["symbol"]),
        _schema("edit_schematic", "Edit the displayed sheet as one undoable batch. "
                "add_symbols: [{ref, symbol:'Library:Symbol', at:[x,y], rot:0|90|180|270, "
                "mirror:'x'|'y', value, footprint, unit, fields:{MPN:...}, dnp}]. "
                "connect: [{net, pins:['U1.1','R1.2'], global:false}] places labels on pins. "
                "wires: [[[x,y],'R1.1',...]] draws polylines. no_connect:['U1.3']. "
                "set:[{ref,value,footprint,datasheet,fields,dnp}]. remove:['R1']; "
                "remove_ids:[uuid] deletes drawing items. texts:[{text,at:[x,y]}]. "
                "Inspect layout afterwards. Native Ctrl+Z undoes the edit.",
                {"add_symbols": array, "connect": array,
                 "wires": {"type": "array", "items": {"type": "array"}},
                 "no_connect": strings, "set": array, "remove": strings,
                 "remove_ids": strings, "texts": array}),
    ]


def item_map(tree):
    result = {}
    for node in tree[1:]:
        if not isinstance(node, list):
            continue
        uid = sexpr.value(node, "uuid")
        if uid:
            if uid in result:
                raise ValueError("Duplicate item UUID: " + uid)
            result[uid] = node
    return result


class LiveProject(schedit.Project):
    def __init__(self, snapshot):
        # Keep the existing planner, but feed it the live sheet instead of reading disk.
        self.ref = project.BoardRef(os.path.splitext(snapshot.filename)[0] + ".kicad_pcb")
        self.ref.sch_path = snapshot.filename
        self.ref.title = os.path.basename(snapshot.filename) or "Unsaved schematic"
        self.name = snapshot.project_name or self.ref.name
        self.created = []
        tree = sexpr.parse(snapshot.schematic, keep_quotes=True)
        if not tree or tree[0] != "kicad_sch":
            raise ValueError("Invalid schematic snapshot")
        self.sheets = [schedit.Sheet(snapshot.filename, tree, "/", snapshot.sheet_path.rstrip("/"))]

    def write(self):
        raise RuntimeError("Live schematic projects must be applied through IPC")


class Backend:
    persona = PERSONA
    snapshot_title = "Live schematic snapshot"

    def __init__(self, ipc):
        self.ipc = ipc
        self.reconnect()

    def reconnect(self):
        """Explicitly select the displayed sheet and start a fresh conversation."""
        from . import libs
        libs.reset()
        self.initial = self.ipc.snapshot()
        self.filename = self.initial.filename
        self.sheet_path = self.initial.sheet_path
        self.ref = LiveProject(self.initial).ref

    schemas = staticmethod(schemas)

    def _snapshot(self):
        snapshot = self.ipc.snapshot(self.filename)
        if snapshot.sheet_path != self.sheet_path:
            raise RuntimeError("The displayed sheet changed. Reopen KiGAD on the desired sheet.")
        return snapshot

    def context_text(self):
        return json.dumps(self._layout(), ensure_ascii=False)

    def _layout(self, refs=None):
        live = LiveProject(self._snapshot())
        result = schedit.layout(live, refs=refs)
        result["wires"] = [{"id": uid, "start": list(a), "end": list(b)}
                           for a, b, uid in live.root.wires()[:400]]
        for entry, node in zip(result["texts"], sexpr.children(live.root.tree, "text")):
            entry["id"] = sexpr.value(node, "uuid")
        result["live"] = True
        result["filename"] = self.filename
        result["sheet_path"] = self.sheet_path
        result["capabilities"] = {"native_undo": True, "disk_writes": False,
                                  "scope": "displayed sheet", "erc": False, "pcb": False}
        return result

    def execute(self, name, inp, env):
        if name == "search_symbols":
            hits, total = symlibs.search(inp.get("query", ""), inp.get("library"), self.ref.dir,
                                        int(inp.get("limit") or 40))
            result = {"matches": total, "symbols": hits}
        elif name == "get_symbol":
            result = symlibs.describe(inp.get("symbol", ""), self.ref.dir)
        elif name == "get_schematic_layout":
            result = self._layout(refs=inp.get("refs"))
            if "preview" in env:
                wanted = {ref.lower() for ref in inp.get("refs") or ()}
                for item in result["symbols"] + result["labels"] + result["texts"] + result["wires"]:
                    if len(env["preview"]) >= LIMIT:
                        break
                    if wanted and item.get("ref", "").lower() not in wanted:
                        continue
                    if "start" in item:
                        path = [item["start"], item["end"]]
                    elif "at" in item:
                        path = [item["at"][:2]]
                    else:
                        continue
                    detail = item.get("ref") or ("Wire" if "start" in item else "Label" if "net" in item else "Text")
                    env["preview"].append(("Inspect " + detail, path, result["paper_mm"]))
        elif name == "edit_schematic":
            snapshot = self._snapshot()
            live = LiveProject(snapshot)
            before = copy.deepcopy(item_map(live.root.tree))
            edit = schedit.Edit(live.ref, inp, create=False, project=live)
            after = item_map(live.root.tree)
            upserts = sorted(uid for uid in after if uid not in before or after[uid] != before[uid])
            removals = sorted(before.keys() - after.keys())
            if not upserts and not removals:
                return "No changes needed."
            confirm = env.get("confirm")
            if not getattr(env.get("config"), "auto_approve", False):
                if confirm is None or not confirm("Edit schematic", "\n".join(edit.lines)):
                    return "User declined the schematic edit."
            reply = self.ipc.apply(snapshot, sexpr.dump(live.root.tree), upserts, removals)
            # IPC compares the original sheet and applies the entire UUID diff.
            # Only publish the trace once the editor has accepted that exact diff.
            if "preview" in env:
                for uid in (upserts + removals)[:LIMIT]:
                    node = after[uid] if uid in after else before[uid]
                    try:
                        at = sexpr.child(node, "at")
                        pts = [at] if at else sexpr.children(sexpr.child(node, "pts") or [], "xy")
                        path = [(float(pt[1]), float(pt[2])) for pt in pts]
                        action = "Remove" if uid in removals else "Edit" if uid in before else "Add"
                        env["preview"].append((action + " " + str(node[0]), path, live.root.paper()))
                    except (TypeError, ValueError, IndexError):
                        continue
            result = {"changed_items": reply.changed_items, "live": True,
                      "undo": "Ctrl+Z in the Schematic Editor", "saved": False,
                      "warnings": edit.warnings}
        else:
            raise ValueError("Unknown schematic tool: " + str(name))
        return json.dumps(result, ensure_ascii=False)
