# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""%APPDATA%/KiGAD/kigad.log - KiCad has no console on Windows, so problems go to a small file."""
import datetime
import os

MAX_BYTES = 512 * 1024


def path():
    from . import config
    return os.path.join(config.app_dir(), "kigad.log")


def write(text):
    try:
        p = path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.exists(p) and os.path.getsize(p) > MAX_BYTES:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.datetime.now().isoformat(timespec="seconds"), text.rstrip()))
    except Exception:
        pass
