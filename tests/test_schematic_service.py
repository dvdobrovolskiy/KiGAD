"""Background lifecycle tests: no paid calls and no real editor documents."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from test_schematic_live import FakeIPC
from kigad import config, mcp
from kigad.schematic_service import DeferredBackend, Instance, Service


def test_deferred_backend_waits_for_a_document():
    ipc = FakeIPC()
    original = ipc.snapshot
    ipc.snapshot = lambda *args: (_ for _ in ()).throw(RuntimeError("no schematic open"))
    backend = DeferredBackend(ipc)
    assert backend._backend is None
    with pytest.raises(RuntimeError, match="no schematic"):
        backend.context_text()
    ipc.snapshot = original
    assert json.loads(backend.context_text())["live"]
    ipc.value.sheet_path = "/new/"
    with pytest.raises(RuntimeError, match="sheet changed"):
        backend.context_text()
    backend.reconnect()
    assert json.loads(backend.context_text())["sheet_path"] == "/new/"


@pytest.fixture
def service(monkeypatch, tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows background plugin lifecycle")
    wx = pytest.importorskip("wx")
    from kigad import schematic_service, schematic_ui
    monkeypatch.setenv("KIGAD_HOME", str(tmp_path))
    cfg = config.Config()
    cfg.telemetry = False
    cfg.schematic_mcp, cfg.schematic_mcp_port, cfg.mcp_token = True, 0, "lifecycle-test"
    monkeypatch.setattr(config.Config, "load", staticmethod(lambda: cfg))
    ipc = FakeIPC()
    ipc.closed = False
    ipc.close = lambda: setattr(ipc, "closed", True)
    monkeypatch.setattr(schematic_service, "SchematicIPC", lambda: ipc)
    # Exercise real window construction and close handling without displaying it.
    monkeypatch.setattr(schematic_ui.SchematicWindow, "Show", lambda self: None)
    monkeypatch.setattr(schematic_ui.SchematicWindow, "Raise", lambda self: None)
    app = wx.App.Get() or wx.App(False)
    app.SetExitOnFrameDelete(False)
    instance = Instance(uuid.uuid4().hex * 2)
    mcp.stop()
    mcp.chat_busy = False
    value = Service(app, instance, SimpleNamespace(alive=lambda: True))
    try:
        yield value, app
    finally:
        value.shutdown()
        app.ProcessPendingEvents()
        instance.close()
        mcp.chat_busy = False
        mcp.init()


def test_server_has_no_assistant_and_close_keeps_server(service):
    value, app = service
    assert value.window is None and not value.owner.IsShown() and mcp.running()
    assert value.backend._backend is None  # no sheet needed to start the server
    value.show_window()
    first = value.window
    assert first is not None
    first.on_close(None)
    assert not first.IsShown() and mcp.running() and not value.backend.ipc.closed
    value.show_window()
    assert value.window is first
    value.parent.alive = lambda: False
    value.tick(None)
    assert not mcp.running() and value.backend.ipc.closed


def test_duplicate_launch_reuses_background_process(service):
    value, app = service
    key = value.instance.authkey.hex()
    duplicate = Instance(key)
    try:
        assert not duplicate.owner
        errors = []
        def show():
            try:
                duplicate.show_existing()
            except Exception as error:
                errors.append(error)
        request = threading.Thread(target=show)
        request.start()
        deadline = time.monotonic() + 6
        while request.is_alive() and time.monotonic() < deadline:
            app.ProcessPendingEvents()
            time.sleep(0.01)
        request.join(timeout=1)
        app.ProcessPendingEvents()
        assert not request.is_alive() and not errors
        assert value.window is not None and mcp.running()
    finally:
        duplicate.close()


def test_background_approval_does_not_create_assistant(service, monkeypatch):
    value, app = service
    import wx
    class DeclinedDialog:
        def __init__(self, *args):
            pass
        def ShowModal(self):
            return wx.ID_NO
        def Destroy(self):
            pass
    monkeypatch.setattr(wx, "MessageDialog", DeclinedDialog)
    result = []
    request = threading.Thread(target=lambda: result.append(value.confirm("Edit", "Remove wire")))
    request.start()
    deadline = time.monotonic() + 5
    while request.is_alive() and time.monotonic() < deadline:
        app.ProcessPendingEvents()
        time.sleep(0.01)
    request.join(timeout=1)
    assert result == [False] and value.window is None
