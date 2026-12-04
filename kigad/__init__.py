# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""KiGAD - AI assistant embedded in the KiCad PCB editor (Claude or any OpenAI-compatible API)."""
__version__ = "1.0.3"

try:
    import pcbnew as _pcbnew
except Exception:           # imported outside KiCad (tests of the non-KiCad modules)
    _pcbnew = None

# KIGAD_NO_REGISTER: set by the tests, which import the package from a plain KiCad Python where
# registering an action plugin is not possible.
import os as _os

if _pcbnew is not None and hasattr(_pcbnew, "ActionPlugin") and not _os.environ.get("KIGAD_NO_REGISTER"):
    try:
        from .plugin import KiGADPlugin
        KiGADPlugin().register()
    except Exception:       # never let a broken plugin stop KiCad from starting
        import traceback
        from . import log as _log
        _log.write("load failed:\n" + traceback.format_exc())
