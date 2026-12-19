# SPDX-License-Identifier: AGPL-3.0-or-later
"""Test the PCM package in a hidden KiCad 10 PCB editor on a disposable board."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import traceback
import urllib.request
from zipfile import ZipFile


def observe():
    import pcbnew
    import wx
    from kigad import context, mcp, plugin, ui

    root = Path(os.environ["KIGAD_HOME"]).parent
    board = pcbnew.GetBoard()
    frame = ui.pcb_frame()
    if Path(board.GetFileName()).resolve() != (root / "demo/pic_programmer.kicad_pcb").resolve():
        titles = [(w.GetTitle(), [c.GetLabel()[:90] for c in w.GetChildren() if c.GetLabel()][:8])
                  for w in wx.GetTopLevelWindows() if isinstance(w, wx.Dialog)]
        raise RuntimeError(f"Disposable board did not load. Windows: {titles}")
    assert Path(mcp.__file__).resolve().is_relative_to(root / "documents")
    assert frame and mcp.running() and ui._activity_view
    before = len(board.GetTracks())
    net = max(context.net_pads(board).items(), key=lambda pair: len(pair[1]))[0]
    (root / "ready").write_text(net, encoding="utf-8")
    seen, lit = set(), set()
    undo = []

    def sample():
        try:
            count = len(pcbnew.GetBoard().GetTracks()) - before
            seen.add(count)
            for fp in pcbnew.GetBoard().GetFootprints():
                if fp.IsBrightened():
                    lit.add(fp.GetReference())
            if (root / "undo").exists() and not mcp.call_in_flight():
                if len(undo) == 2:
                    assert plugin.committer.undo_available
                    assert {0, 1, 2} <= seen, seen
                    assert len(lit) >= 2, lit
                    assert undo == [1, 0], undo
                    (root / "passed").touch()
                    return
                # KiCad assigns an action-specific ID to the Undo menu item.
                bar = frame.GetMenuBar()
                edit = bar.GetMenu(1)
                item = next(i for i in edit.GetMenuItems() if i.GetItemLabelText().startswith("Undo")
                            or i.GetItemLabel().lower().endswith("ctrl+z"))
                ev = wx.CommandEvent(wx.wxEVT_MENU, item.GetId())
                ev.SetEventObject(edit)
                edit.ProcessEvent(ev)
                undo.append(len(pcbnew.GetBoard().GetTracks()) - before)
            wx.CallLater(30, sample)
        except Exception:
            (root / "failure").write_text(traceback.format_exc(), encoding="utf-8")
    sample()


def run():
    source = Path(__file__).resolve().parents[1]
    suite = Path(os.environ["ProgramFiles"]) / "KiCad/10.0"
    temp = Path(tempfile.mkdtemp(prefix="kigad-board-"))
    print("Disposable test directory:", temp, flush=True)
    shutil.copytree(suite / "share/kicad/demos/pic_programmer", temp / "demo")
    sheet = temp / "demo/pic_programmer.kicad_pcb"
    original = sheet.read_bytes()
    version = (source / "version.txt").read_text().strip()
    target = temp / "documents/KiCad/10.0/scripting/plugins/kigad"
    with ZipFile(source / f"dist/KiGAD-{version}-pcm.zip") as archive:
        for name in archive.namelist():
            if name.startswith("plugins/") and not name.endswith("/"):
                path = (target / name[len("plugins/"):]).resolve()
                assert path.is_relative_to(target)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(archive.read(name))
    config = temp / "config/10.0"
    config.mkdir(parents=True)
    for name in ("kicad_common.json", "pcbnew.json", "fp-lib-table", "sym-lib-table", "design-block-lib-table", "kicad.json"):
        template = Path(os.environ["APPDATA"]) / "kicad/10.0" / name
        if template.is_file():
            shutil.copyfile(template, config / name)
    common = config / "kicad_common.json"
    cfg = json.loads(common.read_text(encoding="utf-8")) if common.exists() else {}
    cfg["api"] = {"enable_server": False}
    common.write_text(json.dumps(cfg), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_hex(16)
    (temp / "settings").mkdir()
    (temp / "settings/config.json").write_text(json.dumps(dict(
        mcp=True, mcpPort=port, mcpToken=token, autoApprove=True, telemetry=False)))
    env = dict(os.environ, KIGAD_HOME=str(temp / "settings"), KICAD_CONFIG_HOME=str(temp / "config"),
               KICAD_DOCUMENTS_HOME=str(temp / "documents"), KIGAD_SELFTEST=str(Path(__file__).resolve()),
               KIGAD_SELFTEST_DELAY_MS="4700", TEMP=str(temp), TMP=str(temp))
    for k in ("KIGAD_NO_REGISTER", "PYTHONHOME", "PYTHONPATH", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        env.pop(k, None)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    editor = subprocess.Popen([str(suite / "bin/pcbnew.exe"), str(sheet)], cwd=temp, env=env, startupinfo=startup)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}

    def wait_for(name):
        deadline = time.monotonic() + 35
        while not (temp / name).exists():
            if (temp / "failure").exists():
                raise AssertionError((temp / "failure").read_text(encoding="utf-8"))
            if editor.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"Editor failed to reach {name}")
            time.sleep(.1)

    def rpc(method, **params):
        body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as reply:
            if method == "initialize":
                headers["Mcp-Session-Id"] = reply.headers["Mcp-Session-Id"]
            result = json.load(reply)["result"]
        assert not result.get("isError"), result
        return result

    try:
        wait_for("ready")
        info = rpc("initialize", clientInfo={"name": "PCB smoke"})
        assert info["serverInfo"]["version"] == version
        status = rpc("kigad/status")
        assert status["visual_editing"] and status["agents"][0]["state"] == "Connected"
        rpc("tools/call", name="list_footprints", arguments={"limit": 3})
        net = (temp / "ready").read_text(encoding="utf-8")
        rpc("tools/call", name="add_tracks", arguments={"tracks": [
            {"net": net, "layer": "F.Cu", "points": [[20, 20], [30, 20], [35, 25]]}]})
        (temp / "undo").touch()
        wait_for("passed")
        assert sheet.read_bytes() == original
        print("PASS: live PCB connection, footprint highlights, separate segment commits and two native Undos.")
    finally:
        if editor.poll() is None:
            editor.terminate()
        editor.wait(timeout=15)


if __name__ == "__kigad_selftest__":
    try:
        observe()
    except Exception:
        (Path(os.environ["KIGAD_HOME"]).parent / "failure").write_text(traceback.format_exc(), encoding="utf-8")
elif __name__ == "__main__":
    run()
