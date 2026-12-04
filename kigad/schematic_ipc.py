# SPDX-License-Identifier: AGPL-3.0-or-later
"""Live schematic client for the KiGAD KiCad 10.0.7 source patch.

Uses the same authenticated IPC transport as KiCad's PCB plugins. No file writes,
automatic retries of mutations, or fallback to editing an open file on disk.
"""
import os
import uuid


class SchematicIPC:
    def __init__(self, socket=None, token=None):
        import pynng
        from .ipc_proto.common import envelope_pb2
        from .ipc_proto.schematic import schematic_commands_pb2
        self.envelope = envelope_pb2
        self.messages = schematic_commands_pb2
        socket = socket or os.environ.get("KICAD_API_SOCKET")
        self.token = token or os.environ.get("KICAD_API_TOKEN", "")
        if not socket or not self.token:
            raise RuntimeError("Launch KiGAD from the patched Schematic Editor's plugin toolbar.")
        address = socket if socket.startswith("ipc://") else "ipc://" + socket
        self.socket = pynng.Req0(dial=address, send_timeout=10000, recv_timeout=30000,
                                resend_time=-1)
        self.client_name = "com.kigad.schematic-" + str(uuid.uuid4())

    def close(self):
        self.socket.close()

    def _call(self, request, response_type):
        envelope = self.envelope.ApiRequest()
        envelope.header.kicad_token = self.token
        envelope.header.client_name = self.client_name
        envelope.message.Pack(request)
        self.socket.send(envelope.SerializeToString())
        response = self.envelope.ApiResponse.FromString(self.socket.recv())
        if response.header.kicad_token != self.token:
            raise RuntimeError("KiCad instance changed. Close and reopen the plugin.")
        if response.status.status != self.envelope.AS_OK:
            if response.status.status in (self.envelope.AS_UNHANDLED, self.envelope.AS_UNIMPLEMENTED):
                raise RuntimeError("This editor lacks the live schematic bridge. Run the KiGAD-patched KiCad build.")
            raise RuntimeError(response.status.error_message or
                               "This editor does not support live schematic edits; build the KiGAD KiCad patch.")
        result = response_type()
        if not response.message.Unpack(result):
            raise RuntimeError("Unexpected response from KiCad.")
        return result

    def snapshot(self, filename=""):
        return self._call(self.messages.GetSheetSnapshot(filename=filename), self.messages.SheetSnapshot)

    def apply(self, snapshot, text, upserts, removals, description="KiGAD schematic edit"):
        request = self.messages.ApplySheetItems(
            filename=snapshot.filename, sheet_path=snapshot.sheet_path,
            expected_schematic=snapshot.schematic, schematic=text,
            upsert_ids=upserts, remove_ids=removals, description=description)
        return self._call(request, self.messages.ApplySheetItemsResponse)
