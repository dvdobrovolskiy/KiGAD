# SPDX-License-Identifier: AGPL-3.0-or-later
"""Window-independent schematic MCP lifetime, owned by the launching KiCad process."""
import ctypes
from ctypes import wintypes
import hashlib
import os
import threading
import time
from multiprocessing.connection import Client, Listener

from . import config, family_telemetry, log, mcp, schematic_mcp
from .schematic_ipc import SchematicIPC
from .schematic_tools import Backend


class DeferredBackend:
    """KiCad can load the plugin before opening a schematic."""
    persona = Backend.persona
    snapshot_title = Backend.snapshot_title
    schemas = staticmethod(Backend.schemas)

    def __init__(self, ipc):
        self.ipc = ipc
        self._backend = None
        self.on_reconnect = None

    def _get(self):
        if self._backend is None:
            self._backend = Backend(self.ipc)
        return self._backend

    @property
    def ref(self):
        return self._get().ref

    def reconnect(self):
        # Only replace a valid binding after the new snapshot has been read.
        self._backend = Backend(self.ipc)
        if self.on_reconnect:
            self.on_reconnect()

    def context_text(self):
        return self._get().context_text()

    def execute(self, name, args, env):
        return self._get().execute(name, args, env)


def instance_key():
    token = os.environ.get("KICAD_API_TOKEN", "")
    socket = os.environ.get("KICAD_API_SOCKET", "")
    if not token or not socket:
        raise RuntimeError("Launch KiGAD from the patched KiCad plugin toolbar.")
    return hashlib.sha256((socket + "\0" + token).encode()).hexdigest()


class Instance:
    """Windows mutex prevents duplicate services; authenticated pipe opens the UI."""
    def __init__(self, key):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel.CreateMutexW.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateMutexW(None, False, "Local\\KiGAD-Schematic-" + key)
        error = ctypes.get_last_error()
        if not self.handle:
            raise ctypes.WinError(error)
        self.owner = error != 183  # ERROR_ALREADY_EXISTS
        self.address = r"\\.\pipe\KiGAD-Schematic-" + key
        self.authkey = bytes.fromhex(key)

    def show_existing(self):
        deadline = time.monotonic() + 8
        while True:
            try:
                with Client(self.address, family="AF_PIPE", authkey=self.authkey) as connection:
                    connection.send_bytes(b"show")
                    if not connection.poll(5) or connection.recv_bytes(128) != b"ok":
                        raise RuntimeError("KiGAD background process did not acknowledge the request.")
                return
            except (OSError, EOFError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("KiGAD is starting or shutting down; try the toolbar again.")
                time.sleep(0.1)

    def close(self):
        self.kernel.CloseHandle(self.handle)


class ParentProcess:
    def __init__(self, pid):
        self.pid = pid
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not self.handle:
            raise RuntimeError("The launching KiCad process is no longer available.")

    def alive(self):
        return self.kernel.WaitForSingleObject(self.handle, 0) == 258  # WAIT_TIMEOUT

    def close(self):
        self.kernel.CloseHandle(self.handle)


class Service:
    def __init__(self, app, instance, parent):
        import wx
        self.app, self.instance, self.parent = app, instance, parent
        # wx needs a top-level owner to keep its event loop alive. This owner is
        # never shown, has no taskbar entry, and is not the assistant window.
        self.owner = wx.Frame(None, title="KiGAD background service", style=wx.FRAME_NO_TASKBAR)
        app.SetTopWindow(self.owner)
        self.window = None
        self.closing = False
        self.cfg = config.Config.load()
        family_telemetry.session(self.cfg)
        self.config_stamp = self.settings_stamp()
        self.backend = DeferredBackend(SchematicIPC())
        self.backend.on_reconnect = lambda: wx.CallAfter(self.reset_conversation)
        self.pending = set()
        self.listener = Listener(instance.address, family="AF_PIPE", authkey=instance.authkey)
        schematic_mcp.attach(self.backend, lambda: {"config": self.cfg, "confirm": self.confirm})
        from .activity_view import ActivityView
        self.activity = ActivityView(self.owner, getattr(parent, "pid", None), mcp.current_document)
        mcp.apply(schematic_mcp.settings(self.cfg))
        threading.Thread(target=self.control_loop, name="KiGAD-control", daemon=True).start()
        self.timer = wx.Timer(app)
        app.Bind(wx.EVT_TIMER, self.tick, self.timer)
        self.timer.Start(1000)

    def control_loop(self):
        import wx
        while not self.closing:
            try:
                with self.listener.accept() as connection:
                    if connection.poll(3) and connection.recv_bytes(128) == b"show":
                        wx.CallAfter(self.show_window)
                        connection.send_bytes(b"ok")
            except (OSError, EOFError, ValueError):
                if not self.closing:
                    log.write("KiGAD background control request failed.")

    def show_window(self):
        import wx
        if self.closing:
            return
        mcp.chat_busy = True
        if mcp.call_in_flight():
            mcp.chat_busy = False
            wx.CallLater(200, self.show_window)
            return
        mcp.chat_busy = True
        try:
            if self.window is None:
                from .schematic_ui import SchematicWindow
                self.window = SchematicWindow(self.backend, service=self)
            self.window.Show()
            self.window.Raise()
        except Exception as error:
            wx.MessageBox(str(error), "KiGAD", wx.OK | wx.ICON_ERROR)
        finally:
            mcp.chat_busy = bool(self.window and self.window.running)

    def reset_conversation(self):
        if self.window and not self.closing:
            self.window.agent.reset(self.backend.ref)
            self.window.SetTitle("KiGAD — " + self.backend.ref.title)
            self.window.chat.SetValue("Connected to the displayed sheet. New conversation.\n")

    @staticmethod
    def settings_stamp():
        try:
            stat = os.stat(config.file_path())
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def confirm(self, title, text):
        """Only the approval dialog is shown; no assistant window is needed."""
        import wx
        done = threading.Event()
        answer = [False]

        def ask():
            if self.closing:
                done.set()
                return
            dialog = wx.MessageDialog(None, text, title, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION)
            self.pending.add(dialog)
            try:
                answer[0] = dialog.ShowModal() == wx.ID_YES
            finally:
                self.pending.discard(dialog)
                dialog.Destroy()
                done.set()

        wx.CallAfter(ask)
        while not done.wait(0.2):
            if self.closing:
                return False
        return answer[0] and not self.closing

    def tick(self, event):
        if not self.parent.alive():
            self.shutdown()
            return
        # Settings can also be changed while the assistant is hidden.
        stamp = self.settings_stamp()
        if stamp != self.config_stamp and not mcp.chat_busy and not mcp.call_in_flight():
            mcp.chat_busy = True
            if mcp.call_in_flight():
                mcp.chat_busy = False
                return
            try:
                self.cfg = config.Config.load()
                self.config_stamp = stamp
                mcp.apply(schematic_mcp.settings(self.cfg))
                if self.window:
                    self.window.agent.set_config(self.cfg)
            finally:
                mcp.chat_busy = False

    def shutdown(self):
        import wx
        if self.closing:
            return
        self.closing = True
        mcp.chat_busy = True
        self.timer.Stop()
        for dialog in list(self.pending):
            dialog.EndModal(wx.ID_NO)
        mcp.stop()
        self.listener.close()
        self.backend.ipc.close()
        if self.window:
            self.window.agent.stop()
            self.window.Destroy()
        self.owner.Destroy()
        self.app.ExitMainLoop()


def main(background=False):
    import wx
    app = wx.App(False)
    app.SetExitOnFrameDelete(False)
    instance = parent = service = None
    try:
        instance = Instance(instance_key())
        if not instance.owner:
            if not background:
                instance.show_existing()
            return
        parent = ParentProcess(int(os.environ.get("KICAD_PARENT_PID") or os.getppid()))
        service = Service(app, instance, parent)
        if not background:
            wx.CallAfter(service.show_window)
        app.MainLoop()
    except Exception as error:
        log.write("KiGAD background service: " + str(error))
        if not background:
            wx.MessageBox(str(error), "KiGAD", wx.OK | wx.ICON_ERROR)
    finally:
        if service:
            service.shutdown()
        if parent:
            parent.close()
        if instance:
            instance.close()
