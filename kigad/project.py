# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Identity of the board the editor has open: its files and the key the memory / history stores
use. Only paths are kept - never pcbnew objects, which die when the user loads another board."""
import hashlib
import os
import re

_UUID = re.compile(r'\(uuid\s+"?([0-9a-fA-F-]{36})"?\s*\)')


def _root_sheet_uuid(sch_path):
    """The root schematic carries a UUID that survives renames and moves of the project."""
    try:
        with open(sch_path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(4096)
        m = _UUID.search(head)
        return m.group(1).lower() if m else None
    except Exception:
        return None


class BoardRef:
    def __init__(self, path):
        self.path = os.path.normpath(path) if path else ""
        self.dir = os.path.dirname(self.path) if self.path else ""
        self.name = os.path.splitext(os.path.basename(self.path))[0] if self.path else ""
        base = os.path.join(self.dir, self.name) if self.path else ""
        self.sch_path = base + ".kicad_sch" if base else ""
        self.pro_path = base + ".kicad_pro" if base else ""
        self.dru_path = base + ".kicad_dru" if base else ""
        self.title = os.path.basename(self.path) if self.path else "(unsaved board)"

        raw = None
        if self.has_schematic:
            uid = _root_sheet_uuid(self.sch_path)
            if uid:
                raw = "sch:" + uid
        if raw is None:
            raw = "path:" + (self.path.lower() or "unsaved")
        self.key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @property
    def saved(self):
        return bool(self.path)

    @property
    def has_schematic(self):
        return bool(self.sch_path) and os.path.isfile(self.sch_path)


def of(board):
    """BoardRef of a pcbnew BOARD (or None)."""
    try:
        return BoardRef(board.GetFileName() if board is not None else "")
    except Exception:
        return BoardRef("")
