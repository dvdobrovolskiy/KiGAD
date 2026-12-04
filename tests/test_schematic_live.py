"""Offline live-plugin regression tests; no editor or paid LLM calls."""
import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["KIGAD_NO_REGISTER"] = "1"

from kigad import schedit, sexpr
from kigad.schematic_tools import Backend, LiveProject, item_map
from kigad.ipc_proto.schematic import schematic_commands_pb2 as messages


ROOT = "11111111-1111-4111-8111-111111111111"
WIRE = "22222222-2222-4222-8222-222222222222"
LABEL = "33333333-3333-4333-8333-333333333333"
TEXT = f'''(kicad_sch (version 20250114) (generator "eeschema")
 (uuid {ROOT}) (paper "A4") (lib_symbols)
 (wire (pts (xy 25.4 25.4) (xy 50.8 25.4)) (stroke (width 0) (type default)) (uuid {WIRE}))
 (label "UNSAVED" (at 25.4 25.4 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid {LABEL}))
 (sheet_instances (path "/" (page "1"))) (embedded_fonts no))'''


class FakeIPC:
    def __init__(self):
        self.value = messages.SheetSnapshot(filename="C:/test/project.kicad_sch",
                    sheet_path="/" + ROOT + "/", schematic=TEXT, project_name="project")
        self.calls = []

    def snapshot(self, filename=""):
        if filename and filename != self.value.filename:
            raise RuntimeError("wrong sheet")
        return copy.deepcopy(self.value)

    def apply(self, snapshot, text, upserts, removals):
        if snapshot.schematic != self.value.schematic:
            raise RuntimeError("The schematic changed; read it again")
        self.calls.append((snapshot, text, upserts, removals))
        self.value.schematic = text
        return messages.ApplySheetItemsResponse(changed_items=len(upserts) + len(removals))


@pytest.fixture
def backend():
    return Backend(FakeIPC())


def approved():
    return {"confirm": lambda title, text: True}


def test_reads_unsaved_sheet_without_opening_file(backend, monkeypatch):
    monkeypatch.setattr(schedit.Project, "_read", lambda *args: pytest.fail("disk read"))
    result = json.loads(backend.execute("get_schematic_layout", {}, {}))
    assert result["labels"][0]["net"] == "UNSAVED"
    assert result["wire_segments"] == 1
    assert result["wires"][0]["id"] == WIRE


def test_add_text_is_only_one_upsert_and_preserves_existing_items(backend):
    result = json.loads(backend.execute("edit_schematic", {"texts": [{"text": "Hello", "at": [80, 80]}]}, approved()))
    assert result["changed_items"] == 1 and result["live"] and not result["saved"]
    snapshot, text, upserts, removals = backend.ipc.calls[0]
    before, after = item_map(sexpr.parse(TEXT)), item_map(sexpr.parse(text))
    assert before[WIRE] == after[WIRE] and before[LABEL] == after[LABEL]
    assert snapshot.schematic == TEXT and not removals and len(upserts) == 1


def test_remove_wire_uses_removal_id(backend):
    backend.execute("edit_schematic", {"remove_ids": [WIRE]}, approved())
    assert backend.ipc.calls[0][2:] == ([], [WIRE])


def test_rejected_edit_never_reaches_ipc(backend):
    result = backend.execute("edit_schematic", {"remove_ids": [WIRE]}, {"confirm": lambda *a: False})
    assert "declined" in result and backend.ipc.calls == []


def test_missing_confirmation_fails_closed(backend):
    backend.execute("edit_schematic", {"remove_ids": [WIRE]}, {})
    assert backend.ipc.calls == []


def test_auto_approval_is_respected(backend):
    backend.execute("edit_schematic", {"remove_ids": [WIRE]},
                    {"config": SimpleNamespace(auto_approve=True)})
    assert len(backend.ipc.calls) == 1


def test_manual_edit_during_confirmation_rejects_stale_write(backend):
    def confirm(*args):
        backend.ipc.value.schematic = TEXT.replace("UNSAVED", "MANUAL")
        return True
    with pytest.raises(RuntimeError, match="changed"):
        backend.execute("edit_schematic", {"remove_ids": [WIRE]}, {"confirm": confirm})
    assert backend.ipc.calls == [] and "MANUAL" in backend.ipc.value.schematic


def test_sheet_navigation_rejects_reusing_old_conversation(backend):
    backend.ipc.value.sheet_path = "/different/"
    with pytest.raises(RuntimeError, match="sheet changed"):
        backend.execute("get_schematic_layout", {}, {})


def test_live_project_never_writes_files(backend):
    with pytest.raises(RuntimeError, match="IPC"):
        LiveProject(backend.initial).write()


def test_duplicate_uuid_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        item_map(["kicad_sch", ["text", ["uuid", WIRE]], ["wire", ["uuid", WIRE]]])


def test_invalid_plan_does_not_apply(backend):
    with pytest.raises(Exception):
        backend.execute("edit_schematic", {"connect": [{"net": "GND", "pins": ["NOPE.1"]}]}, approved())
    assert backend.ipc.calls == []


def test_project_name_and_instance_path_preserved(backend):
    backend.ipc.value.filename = "C:/test/child.kicad_sch"
    live = LiveProject(backend.ipc.value)
    assert live.name == "project"
    assert live.root.instance_path == "/" + ROOT


def test_agent_import_does_not_require_pcbnew():
    from kigad.agent import Agent
    assert callable(Agent)


def test_transport_checks_envelope_and_roundtrips(monkeypatch):
    from kigad.schematic_ipc import SchematicIPC
    from kigad.ipc_proto.common import envelope_pb2 as envelope
    import pynng

    class Socket:
        def __init__(self, **kwargs):
            assert kwargs["dial"] == "ipc://test"
            assert kwargs["resend_time"] == -1
        def send(self, data):
            request = envelope.ApiRequest.FromString(data)
            assert request.header.kicad_token == "token"
            assert request.message.Is(messages.GetSheetSnapshot.DESCRIPTOR)
        def recv(self):
            reply = envelope.ApiResponse()
            reply.header.kicad_token = "token"
            reply.status.status = envelope.AS_OK
            reply.message.Pack(FakeIPC().value)
            return reply.SerializeToString()
        def close(self):
            pass
    monkeypatch.setattr(pynng, "Req0", Socket)
    with_client = SchematicIPC("test", "token")
    assert with_client.snapshot().schematic == TEXT
    with_client.close()


def test_transport_rejects_wrong_instance(monkeypatch):
    from kigad.schematic_ipc import SchematicIPC
    from kigad.ipc_proto.common import envelope_pb2 as envelope
    client = object.__new__(SchematicIPC)
    client.envelope = envelope
    client.token = "expected"
    client.client_name = "test"
    response = envelope.ApiResponse()
    response.header.kicad_token = "different"
    client.socket = SimpleNamespace(send=lambda data: None, recv=response.SerializeToString)
    with pytest.raises(RuntimeError, match="instance changed"):
        client._call(messages.GetSheetSnapshot(), messages.SheetSnapshot)


def test_add_connect_update_symbols_accepted_by_kicad_cli(backend, monkeypatch, tmp_path):
    """Use KiCad's real parser/netlist exporter to check the native payload we send."""
    import subprocess
    import xml.etree.ElementTree as ET
    from kigad import symlibs
    install = Path("C:/Program Files/KiCad/10.0")
    cli = install / "bin/kicad-cli.exe"
    library = install / "share/kicad/symbols/Device.kicad_sym"
    if not cli.is_file() or not library.is_file():
        pytest.skip("KiCad CLI and Device library are not installed")
    monkeypatch.setattr(symlibs, "table", lambda *args: {"Device": str(library)})
    backend.execute("edit_schematic", {
        "add_symbols": [
            {"ref": "R1", "symbol": "Device:R", "at": [80, 80], "value": "10k"},
            {"ref": "R2", "symbol": "Device:R", "at": [110, 80], "value": "10k"}],
        "connect": [{"net": "TEST", "pins": ["R1.1", "R2.1"]}]}, approved())
    backend.execute("edit_schematic", {"set": [{"ref": "R1", "value": "22k"}]}, approved())
    snapshot, text, upserts, removals = backend.ipc.calls[-1]
    assert len(upserts) == 1 and not removals
    schematic = tmp_path / "project.kicad_sch"
    schematic.write_text(text, encoding="utf-8")
    netlist = tmp_path / "project.net"
    result = subprocess.run([str(cli), "sch", "export", "netlist", "--format", "kicadxml",
                             "--output", str(netlist), str(schematic)], capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    root = ET.parse(netlist).getroot()
    components = {c.attrib["ref"]: c.findtext("value") for c in root.findall("./components/comp")}
    assert components["R1"] == "22k" and components["R2"] == "10k"
    nets = [{(n.attrib["ref"], n.attrib["pin"]) for n in net.findall("node")}
            for net in root.findall("./nets/net")]
    assert any({("R1", "1"), ("R2", "1")} <= pins for pins in nets)


def test_assistant_calls_schematic_backend_without_pcb_editor(backend, monkeypatch, tmp_path):
    from kigad import config
    from kigad.agent import Agent
    monkeypatch.setenv("KIGAD_HOME", str(tmp_path))
    replies = iter([
        {"content": [{"type": "tool_use", "id": "edit1", "name": "edit_schematic",
                      "input": {"remove_ids": [WIRE]}}], "stop_reason": "tool_use"},
        {"content": [{"type": "text", "text": "Removed the wire."}], "stop_reason": "end_turn"}])
    cfg = config.Config()
    cfg.telemetry = False
    agent = Agent(cfg, backend=backend)
    agent.client = SimpleNamespace(streams=False, create_message=lambda *a, **k: next(replies))
    output = []
    agent.ask(backend.ref, "Remove the wire", output.append, lambda text: None,
              lambda fn: fn(), lambda *args: True)
    assert len(backend.ipc.calls) == 1
    assert "Removed the wire." in "".join(output)
    assert agent.state(backend.ref, lambda fn: fn()).system[0]["text"] == backend.persona


def test_schematic_window_constructs_without_pcbnew(backend, monkeypatch, tmp_path):
    wx = pytest.importorskip("wx")
    from kigad import config
    from kigad.schematic_ui import SchematicWindow
    monkeypatch.setenv("KIGAD_HOME", str(tmp_path))
    monkeypatch.setattr(config.Config, "load", staticmethod(config.Config))
    app = wx.App.Get() or wx.App(False)
    window = SchematicWindow(backend)
    assert "project.kicad_sch" in window.GetTitle()
    assert window.agent.backend is backend
    window.Destroy()
    app.ProcessPendingEvents()


def test_external_plugin_respects_editor_config_home(monkeypatch, tmp_path):
    from kigad import libs
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("KIGAD_KICAD_VERSION", "10.0")
    assert Path(libs.settings_dir()) == tmp_path / "10.0"
