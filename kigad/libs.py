# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Footprint libraries: nickname -> folder, search, load.

pcbnew.FootprintLoad() wants the PATH of a .pretty folder, while schematics name footprints as
"Nickname:Footprint". The nickname -> path mapping lives in the fp-lib-table files (the user's
global one, the project's, and nested "Table" entries such as KiCad's stock libraries), with
${VARS} that come from KiCad's own configuration. This module resolves all of that.
"""
import json
import os
import re
import sys

from . import sexpr

_VAR = re.compile(r"\$\{([^}]+)\}")
_tables = {}            # (project_dir) -> {nickname: path}
_names = {}             # lib path -> (mtime, [footprint names])


def kicad_version():
    """'10.0' - the folder KiCad uses for this version's settings."""
    if os.environ.get("KIGAD_KICAD_VERSION"):
        return os.environ["KIGAD_KICAD_VERSION"]
    try:
        import pcbnew
        m = re.match(r"(\d+)\.(\d+)", pcbnew.Version())
        if m:
            return "%s.%s" % (m.group(1), m.group(2))
    except Exception:
        pass
    return ""


def settings_dir():
    if os.environ.get("KICAD_CONFIG_HOME"):
        return os.path.join(os.environ["KICAD_CONFIG_HOME"], kicad_version())
    try:
        import pcbnew
        p = pcbnew.GetSettingsManager().GetUserSettingsPath()
        if p and os.path.isdir(p):
            return p
    except Exception:
        pass
    base = os.environ.get("APPDATA") or os.path.expanduser("~/.config")
    return os.path.join(base, "kicad", kicad_version())


def install_share():
    """<KiCad>/share/kicad, found from the running executable (<KiCad>/bin/...)."""
    for exe in (sys.executable, getattr(sys, "_base_executable", ""), sys.argv[0] if sys.argv else ""):
        if not exe:
            continue
        root = os.path.dirname(os.path.dirname(os.path.realpath(exe)))
        p = os.path.join(root, "share", "kicad")
        if os.path.isdir(p):
            return p
    return ""


def _env(project_dir):
    env = dict(os.environ)
    share = install_share()
    major = (kicad_version().split(".") or [""])[0]
    # An IPC plugin's venv (and a custom KiCad runtime) may contain no libraries.
    # Fall back to the matching stock installation; explicit environment/config
    # paths still take precedence over these defaults.
    stock = os.path.join(os.environ.get("ProgramFiles", "C:/Program Files"),
                         "KiCad", kicad_version(), "share", "kicad")
    for suffix, folder in (("FOOTPRINT", "footprints"), ("3DMODEL", "3dmodels"), ("SYMBOL", "symbols")):
        available = next((os.path.join(root, folder) for root in (share, stock)
                          if root and os.path.isdir(os.path.join(root, folder))), "")
        if available:
            for v in filter(None, {major, "10", "9", "8", "7", "6"}):
                env.setdefault("KICAD%s_%s_DIR" % (v, suffix), available)
    try:
        with open(os.path.join(settings_dir(), "kicad_common.json"), "r", encoding="utf-8") as f:
            vars_ = (json.load(f).get("environment") or {}).get("vars") or {}
        for k, v in vars_.items():
            if v:
                env[k] = v
    except Exception:
        pass
    if project_dir:
        env["KIPRJMOD"] = project_dir
    return env


def _expand(uri, env):
    return os.path.normpath(_VAR.sub(lambda m: env.get(m.group(1), m.group(0)), uri))


def _read_table(path, env, out, depth=0):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            root = sexpr.parse(f.read())
    except Exception:
        return
    for lib in sexpr.children(root or [], "lib"):
        name = sexpr.value(lib, "name")
        uri = _expand(sexpr.value(lib, "uri"), env)
        if sexpr.value(lib, "type") == "Table":
            if depth < 4:
                _read_table(uri, env, out, depth + 1)
        elif name and "disabled" not in lib:
            out.setdefault(name, uri)


def table(project_dir="", name="fp-lib-table"):
    """{nickname: path} of a library table ('fp-lib-table' or 'sym-lib-table') - project libraries
    win over global ones, like in KiCad."""
    key = (project_dir or "", name)
    if key in _tables:
        return _tables[key]
    env = _env(project_dir)
    out = {}
    if project_dir:
        _read_table(os.path.join(project_dir, name), env, out)
    _read_table(os.path.join(settings_dir(), name), env, out)
    _tables[key] = out
    return out


def reset():
    _tables.clear()
    _names.clear()


def footprint_names(lib_path):
    try:
        mtime = os.stat(lib_path).st_mtime_ns
    except Exception:
        return []
    hit = _names.get(lib_path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        names = sorted(n[:-10] for n in os.listdir(lib_path) if n.endswith(".kicad_mod"))
    except Exception:
        names = []
    _names[lib_path] = (mtime, names)
    return names


def split_id(fpid):
    """'Resistor_SMD:R_0603_1608Metric' -> ('Resistor_SMD', 'R_0603_1608Metric')."""
    if ":" not in (fpid or ""):
        raise ValueError("Footprint id must look like 'Library:Footprint', got '%s'." % fpid)
    lib, name = fpid.split(":", 1)
    return lib.strip(), name.strip()


def resolve(fpid, project_dir=""):
    """(library folder, footprint name) of a 'Library:Footprint' id; raises with a useful message."""
    lib, name = split_id(fpid)
    path = table(project_dir).get(lib)
    if not path:
        raise ValueError("Footprint library '%s' is not in the fp-lib-table (global or project)." % lib)
    if not os.path.isfile(os.path.join(path, name + ".kicad_mod")):
        close = [n for n in footprint_names(path) if name.lower() in n.lower()][:8]
        raise ValueError("Library '%s' has no footprint '%s'.%s"
                         % (lib, name, (" Similar: " + ", ".join(close)) if close else ""))
    return path, name


def load(fpid, project_dir=""):
    """A new, unplaced pcbnew.FOOTPRINT loaded from its library."""
    import pcbnew
    path, name = resolve(fpid, project_dir)
    fp = pcbnew.FootprintLoad(path, name)
    if fp is None:
        raise ValueError("KiCad could not load '%s' from %s." % (name, path))
    lib, _ = split_id(fpid)
    fp.SetFPID(pcbnew.LIB_ID(lib, name))
    return fp


def search(query, library=None, project_dir="", limit=40):
    """Footprints whose 'Library:Name' contains every word of the query (case-insensitive)."""
    words = [w for w in re.split(r"[\s,]+", (query or "").lower()) if w]
    libf = (library or "").lower()
    hits = []
    total = 0
    for lib, path in sorted(table(project_dir).items()):
        if libf and libf not in lib.lower():
            continue
        for name in footprint_names(path):
            full = lib + ":" + name
            low = full.lower()
            if all(w in low for w in words):
                total += 1
                if len(hits) < limit:
                    hits.append(full)
    return hits, total
