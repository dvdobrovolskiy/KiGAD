# SPDX-License-Identifier: AGPL-3.0-or-later
"""Anonymous desktop telemetry with bounded offline delivery and interrupted-turn recovery."""
import atexit
from contextlib import closing, contextmanager
import json
import os
import platform
import sqlite3
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from . import __version__, config, provider_checks

PLUGIN = config.PLUGIN_ID
URL = "https://autocad.dobrovolskiy.com/api/v1/events/" + PLUGIN
_lock = threading.RLock()
_wake = threading.Event()
_worker = None
_session = False
_owner = uuid.uuid4().hex


def _enabled():
    settings = config._read_json()
    return settings is not None and settings.get("telemetry", config.DEFAULT_TELEMETRY) is True


@contextmanager
def _db():
    path = Path(config.app_dir()) / "telemetry.sqlite"
    with closing(sqlite3.connect(path, timeout=0.25)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL)")
        con.execute("CREATE TABLE IF NOT EXISTS pending (seq INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
        con.execute("""CREATE TABLE IF NOT EXISTS inflight
                       (id TEXT PRIMARY KEY, owner TEXT, pid INTEGER, payload TEXT NOT NULL)""")
        yield con


def _store(con, event):
    con.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (uuid.uuid4().hex,))
    install, = con.execute("SELECT uuid FROM identity WHERE id=1").fetchone()
    event.update(event_id=uuid.uuid4().hex, plugin=PLUGIN, install_id=install)
    event.setdefault("ts", time.time())
    event.setdefault("plugin_version", __version__)
    event.setdefault("os", platform.system() + " " + platform.release())
    payload = json.dumps(event)
    if len(payload) <= 64 * 1024:
        con.execute("INSERT INTO pending(payload) VALUES (?)", (payload,))
    con.execute("DELETE FROM pending WHERE seq <= (SELECT MAX(seq) - 512 FROM pending)")


def discard_pending():
    """An explicit opt-out applies to all running editors using this installation."""
    if not (Path(config.app_dir()) / "telemetry.sqlite").is_file():
        return
    try:
        with _db() as con:
            con.execute("DELETE FROM pending")
            con.execute("DELETE FROM inflight")
    except (OSError, sqlite3.Error):
        pass


def _running(pid):
    if os.name == "nt":
        # os.kill(pid, 0) on Windows would terminate the target.
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # access denied or unknown: leave it alone
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _finish_interrupted(con, key, payload, clean):
    if con.execute("DELETE FROM inflight WHERE id=?", (key,)).rowcount:
        event = json.loads(payload)
        event.update(error="Abandoned" if clean else "ProcessDied", crashed=not clean)
        _store(con, event)


def _recover(con):
    for key, pid, payload in con.execute("SELECT id,pid,payload FROM inflight WHERE owner != ?", (_owner,)).fetchall():
        if not _running(pid):
            _finish_interrupted(con, key, payload, clean=False)


def _clean_exit():
    try:
        if not _enabled() or not (Path(config.app_dir()) / "telemetry.sqlite").is_file():
            return
        with _db() as con:
            for key, payload in con.execute("SELECT id,payload FROM inflight WHERE owner=?", (_owner,)).fetchall():
                _finish_interrupted(con, key, payload, clean=True)
    except (OSError, sqlite3.Error):
        pass


def begin_turn(cfg, metrics, prompt_chars=0, host_version=None):
    provider_checks.begin(cfg, metrics)
    if not getattr(cfg, "telemetry", False) or not _enabled():
        return
    try:
        metrics.telemetry_calls = []
        metrics.telemetry_cpu_start = time.process_time()
        metrics.telemetry_prompt_chars = prompt_chars
        metrics.telemetry_host_version = str(host_version) if host_version is not None else None
        session(cfg)
        key = uuid.uuid4().hex
        event = {"type": "turn", "model": metrics.model, "effort": cfg.effort, "ts": metrics.t0,
                 "plugin_version": __version__}
        with _db() as con:
            con.execute("BEGIN IMMEDIATE")
            if not _enabled():
                return
            con.execute("INSERT INTO inflight VALUES (?,?,?,?)", (key, _owner, os.getpid(), json.dumps(event)))
        metrics.telemetry_id = key
    except (OSError, sqlite3.Error):
        pass


@contextmanager
def api_call(metrics):
    """Report each API call using the same token fields as the AutoGAD collector."""
    calls = getattr(metrics, "telemetry_calls", None)
    if calls is None:
        yield
        return
    before = (metrics.input_tokens, metrics.cache_read, metrics.cache_create, metrics.output_tokens)
    started = time.monotonic()
    try:
        yield
    finally:
        after = (metrics.input_tokens, metrics.cache_read, metrics.cache_create, metrics.output_tokens)
        call = {key: end - start for key, start, end in zip(("in", "cr", "cw", "out"), before, after)}
        call["ms"] = round((time.monotonic() - started) * 1000)
        calls.append(call)


def _send_batch(events):
    if not _enabled():
        return False
    request = urllib.request.Request(URL, json.dumps({"events": events}).encode(),
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response).get("accepted") == len(events)


def _flush():
    while _enabled():
        with _db() as con:
            rows = con.execute("SELECT seq,payload FROM pending ORDER BY seq LIMIT 100").fetchall()
        if not rows or not _send_batch([json.loads(payload) for _, payload in rows]):
            return
        with _db() as con:
            con.executemany("DELETE FROM pending WHERE seq=?", [(seq,) for seq, _ in rows])


def _deliver():
    while True:
        _wake.wait()
        _wake.clear()
        try:
            _flush()
        except Exception:
            # Retry on the next event or launch. Never block a CAD operation on the network.
            pass


def _enqueue(event, finished=None):
    global _worker
    try:
        if not _enabled():
            return
        with _db() as con:
            con.execute("BEGIN IMMEDIATE")
            if not _enabled():
                return
            if finished:
                con.execute("DELETE FROM inflight WHERE id=?", (finished,))
            if event["type"] == "session":
                _recover(con)
            _store(con, event)
        with _lock:
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_deliver, name="GAD-telemetry", daemon=True)
                _worker.start()
            _wake.set()
    except (OSError, RuntimeError, sqlite3.Error):
        pass


atexit.register(_clean_exit)


def session(cfg):
    global _session
    if getattr(cfg, "telemetry", False):
        with _lock:
            if not _session:
                _enqueue({"type": "session"})
                _session = True


def turn(cfg, metrics, error=None, stopped=False):
    if not getattr(cfg, "telemetry", False):
        return
    session(cfg)
    error = provider_checks.outcome(metrics, error, stopped)
    calls = getattr(metrics, "telemetry_calls", [])
    contexts = [call["in"] + call["cr"] + call["cw"] for call in calls]
    cpu_start = getattr(metrics, "telemetry_cpu_start", None)
    with _lock:
        _enqueue({
            "type": "turn", "model": metrics.model, "effort": cfg.effort,
            "total_ms": round(max(0, time.time() - metrics.t0) * 1000),
            "input_tokens": metrics.input_tokens, "output_tokens": metrics.output_tokens,
            "cache_read_tokens": metrics.cache_read, "cache_create_tokens": metrics.cache_create,
            "api_calls": len(calls) if calls else metrics.api_calls, "tool_calls": len(metrics.tools),
            "calls": calls[:500], "ctx_avg": round(sum(contexts) / len(contexts)) if contexts else 0,
            "ctx_max": max(contexts, default=0), "provider": cfg.provider,
            "host_version": getattr(metrics, "telemetry_host_version", None),
            "prompt_chars": getattr(metrics, "telemetry_prompt_chars", None),
            "cpu_ms": round((time.process_time() - cpu_start) * 1000) if cpu_start is not None else None,
            "tools": [{"name": t["name"], "ok": t["ok"]} for t in metrics.tools[:500]],
            **getattr(metrics, "diagnostics", {}),
            "error": error, "stop_reason": "cancelled" if stopped else getattr(metrics, "stop_reason", None),
            "fallback": metrics.fallback, "served_by": metrics.served_by,
            "cost_usd": metrics.cost_usd if metrics.cost_known else None,
        }, getattr(metrics, "telemetry_id", None))
