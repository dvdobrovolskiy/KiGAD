# Live schematic plugin for the KiCad 10.0.7 source patch

This extension requires KiGAD-host, the unofficial KiCad® 10.0.7 fork that provides
live schematic IPC and automatic plugin startup. Build and run the fork to use
the schematic extension. The PCB plugin and its file-based schematic workflow run
on stock KiCad 10. [Host source](https://github.com/dvdobrovolskiy/KiGAD-host) ·
[Host build instructions](https://github.com/dvdobrovolskiy/KiGAD-host/blob/feature/schematic-ipc-and-plugin-services/docs/kigad/BUILD.md)

The schematic plugin opens its own assistant window from the schematic toolbar.
It uses the same provider, API key, model configuration, assistant loop and schematic
edit planner as the PCB plugin. It does not require the PCB Editor or `pcbnew`.
It is an external IPC window, not an embedded wx docking pane.

## Behavior

- Reads the displayed sheet from the editor, including unsaved changes.
- Adds symbols from project/global libraries, wires, labels, no-connects and notes.
- Changes symbol values, footprints, datasheets and custom fields; removes items.
- Sends one accepted batch through `SCH_COMMIT`, for native undo and redraw.
- Does not write the schematic file. Save normally in KiCad.
- Refuses edits if the sheet changes after it was read, or the editor is busy drawing.
- Parses proposed content in a detached schematic before touching live items.
- Uses explicit item UUID lists: unrelated items and sheet/page metadata are preserved.

The bridge currently edits one displayed, non-repeated sheet. Creating/deleting
hierarchical sheets, changing groups/tables/images, page metadata, shared-sheet
instances, embedded files and document-wide library changes are not supported.
The assistant does not yet expose live ERC, netlist export, schematic screenshots
or PCB synchronization. Run ERC in KiCad. Click **Reconnect sheet** after navigating
to another sheet; this starts a fresh conversation. Existing PCB `ActionPlugin` scripts cannot be imported unchanged;
schematic plugins use the IPC interface below.

## Build and install

For the full custom suite and both KiGAD extensions on this workspace:

```powershell
C:\MEGA\Hobby\kicad\make-exe.ps1
C:\MEGA\Hobby\KiGAD\install-full.ps1
C:\MEGA\Hobby\kicad\dist\KiCad-full\bin\kicad.exe
```

The runnable KiCad folder includes the required DLLs and resources. Keep it together.
Symbol/footprint/3D libraries still come from the stock KiCad installation. Restart
existing KiGAD windows after installing an update. The PCB plugin and schematic IPC
plugin are installed separately and share the provider/key/model settings.

## Local schematic MCP server

**Visual editing** defaults on and shares the PCB preference. The server tells connected
agents to submit one logical edit at a time. A colored badge identifies each connection
and shows the active operation, even when the chat window is hidden. On Windows the
foreground editor gets a small sheet preview with the location of each inspected or
changed item. Pass `refs` to `get_schematic_layout` to focus the preview on those symbols.

The bridge exposes sheet coordinates and a revision-checked commit. KiGAD reads a
consistent snapshot and previews up to 48 items. It traces edits after KiCad accepts
the entire UUID diff. Each approved sheet request remains one native Undo step.
Use `agent_name` to distinguish agents sharing a connection, and read `get_context`
again after a sheet reconnect.

With the background-startup KiCad patch, the loaded plugin starts its background
process automatically when KiCad starts (project manager or standalone editor).
The MCP listener starts when **Local schematic MCP server** is enabled in KiGAD
settings. No assistant window needs to be opened. It can start before a schematic
is open; document tools report an error until a sheet is available.

The current prepared build is `C:\MEGA\Hobby\kicad\dist\KiCad-full-background\bin\kicad.exe`.
The earlier full-suite build does not include the startup hook. Both KiCad's IPC
API and the KiGAD MCP setting must be enabled. PCB MCP already starts when the
legacy PCB plugin loads and its MCP setting is enabled.

The **KiGAD Schematic** toolbar button opens the optional chat/settings window in
the existing background process. Closing that window hides it; MCP keeps running.
**MCP connection** shows status and a copyable registration command, including the
bearer token. No LLM API key is needed for MCP calls. Disabling the MCP setting stops
the listener; exiting its owning KiCad process stops the background process.

The default endpoint is `http://127.0.0.1:7714/mcp`, registered as `kigad-schematic`.
PCB MCP remains `kigad` on port 7713. AutoGAD can keep its port 7711. These listeners
can run together. Settings keys are `schematicMcp`, `schematicMcpPort` and the shared
`mcpToken`; they do not toggle or change the PCB listener.

Tools: `get_context`, `get_schematic_layout`, `search_symbols`, `get_symbol`,
`edit_schematic`, `reconnect_current_sheet`. They use the same live snapshot/planner/IPC path as chat, including
unsaved edits. Accepted edits are native undo steps and never save the file. Save,
undo/redo and ERC remain in KiCad. The first read selects a sheet; after navigation,
call `reconnect_current_sheet` and inspect the new context before editing. The chat
window also has **Reconnect sheet**. MCP never silently switches a bound sheet.

The server accepts loopback HTTP with bearer authentication and rejects browser
Origin requests. Editing shows a separate confirmation dialog unless **Auto-approve
edits** is enabled; the assistant window stays hidden. A declined edit is an MCP
error. Calls serialize; chat and MCP cannot operate concurrently. Reconnecting waits
for active calls to finish. Pending approvals are declined when KiCad exits.

Repeated toolbar clicks reuse one service per KiCad instance through an authenticated
local pipe. Different KiCad instances still need different configured MCP ports:
an occupied port is reported, never silently replaced. Restart existing KiCad and
KiGAD processes after installing this update.

The custom manifest action property `run-at-startup: true` launches the plugin's
`background.py` after dependency setup. It runs once per KiCad process, including
across plugin rescans; ordinary toolbar actions remain manual. Startup actions are
disabled in headless KiCad CLI processes. KiCad passes `KICAD_PARENT_PID` alongside
the IPC socket and token so the plugin can track its owner without polling documents.

## Schematic-only development build

Source: `C:\MEGA\Hobby\kicad\kicad-source-mirror-10.0.7`.
Build with `KICAD_IPC_API=ON`. The repository includes a `vcpkg.json` manifest.
The prepared build script for this machine is:

```powershell
pwsh -File C:\MEGA\Hobby\kicad\build-schematic.ps1
```

It uses `vcpkg-ci` pinned to `66c0373dc7fca549e5803087b9487edfe3aca0a1`, SWIG
4.3.1, the official public NuGet cache, and vcpkg's downloaded tool versions.
`tools/ci-triplets` holds a CRLF copy of KiCad's triplet because line endings affect
the package hashes. See [KiCad's Windows build guide](https://dev-docs.kicad.org/en/build/windows-msvc/).
It uses Ninja and the installed Visual Studio 2026 compiler. The output directory
is `C:\MEGA\Hobby\kicad\build-ninja`; cached dependencies remain in `build-ci`.

Use a separate build/install prefix to run the custom editor with its matching
`kiapi`, `kicommon` and other libraries; do not copy a lone executable over the
stock installation. Both ends of this extension must use the new protobuf schema.
The prepared launcher sets the matching DLL and Python paths:

```powershell
pwsh -File C:\MEGA\Hobby\kicad\run-schematic.ps1 -Schematic C:\path\project.kicad_sch
```

Python bindings are included. To regenerate after changing the protocol, use an
environment with `grpcio-tools` installed:

```powershell
python tools/generate_schematic_proto.py C:\MEGA\Hobby\kicad\kicad-source-mirror-10.0.7
```

Install the plugin with `pwsh -File install-schematic.ps1`, enable the IPC API in
KiCad Preferences, then reload plugins. KiCad creates a separate Python environment
and installs `schematic_plugin/requirements.txt`; its Python interpreter needs venv
and pip support. The plugin goes in `Documents\KiCad\10.0\plugins`, separate from
the legacy `scripting\plugins` directory. Use **KiGAD Schematic** on the toolbar.

## IPC contract

Schema: `api/proto/schematic/schematic_commands.proto`, package
`kiapi.schematic.types`. Transport and envelopes are the normal KiCad IPC API;
the launcher's `KICAD_API_SOCKET` and `KICAD_API_TOKEN` select the editor instance.

1. `GetSheetSnapshot` returns the absolute filename, current sheet path, project
   name and native schematic text. An optional filename must match the displayed sheet.
2. `ApplySheetItems` takes that exact filename/path/text, proposed native schematic
   text, `upsert_ids`, `remove_ids` and an undo description. Only listed items change.
3. Any intervening editor change rejects the batch. Read again and re-plan; do not
   blindly retry a mutation after a transport timeout.
4. Supported native items: symbols, wire/bus/graphic lines, junctions, no-connects,
   local/global/hierarchical labels, text, text boxes, shapes and bus entries.
5. The bridge uses its own single commit. Finish existing BeginCommit/EndCommit
   transactions first. Generic schematic CreateItems/GetItems coverage remains
   incomplete; use these bridge commands with this patch.
6. The schematic editor also accepts the existing `RunAction` command, matching
   PCB's low-level action interface. This includes native undo/redo. Action names
   are internal KiCad details and may change; finish outstanding API commits first.

The Python `kigad.schematic_ipc.SchematicIPC` client can be used by other plugins.
`LiveProject` and `Backend` in `schematic_tools.py` adapt KiGAD's planner to it.

## Validation

```powershell
python -m pytest tests/test_schematic_live.py tests/test_schematic_mcp.py tests/test_schematic_service.py -q
python tests/test_core.py
python tools/smoke_schematic_mcp.py
python tools/smoke_schematic_startup.py
python tools/smoke_schematic_startup.py C:\MEGA\Hobby\kicad\dist\KiCad-full-background --manager
```

Tests cover unsaved snapshots, UUID deltas, declined/missing approvals, stale edits,
sheet navigation/reconnection, transport envelopes, assistant dispatch, window construction,
authenticated HTTP MCP, server restart, busy handling and library discovery.
The smoke script uses this workspace's packaged KiCad and live-test configuration,
launches its own hidden editor on a disposable schematic, reads a library symbol,
and verifies MCP read/add/remove without changing the saved file. It closes only
the editor it launched; it makes no LLM requests.
When KiCad 10 is installed, a CLI test checks generated symbol values and electrical
connectivity. These tests do not substitute for running the modified C++ editor.
The native `qa_eeschema` target also contains `TransientSchematicPreservesLiveEditorState`
and `MalformedTransientSchematicPreservesLiveEditorState` regression tests.
Run them with `C:\MEGA\Hobby\kicad\test-schematic-native.ps1` after building.

Verified on this Windows build:

- Release editor and native test executable built successfully with MSVC/Ninja.
- Background lifecycle tests cover lazy document connection, duplicate launches,
  hiding/reopening chat, separate approval dialogs and parent-process shutdown.
- The packaged full KiCad executable passed the live MCP read/add/remove and unchanged-file check.
- Both native regression tests passed during the original bridge validation.
- Live IPC added R1/R2 and net labels, updated R1, deleted it, and rejected a stale snapshot.
- Native undo/redo restored each batch, including undoing the entire add operation in one step.
- Edits left the original file unchanged until native Save; the saved schematic reopened correctly.
- KiCad CLI verified R1=22k, R2=10k and connectivity between R1.1 and R2.1 in the saved netlist.
- KiCad created the installed plugin environment, its dependencies imported successfully,
  and the installed assistant window connected to the live editor.

The live checks are in `C:\MEGA\Hobby\kicad\live-smoke.py`. UI automation was unavailable
in this session, so toolbar-click behavior and visual redraw were not independently inspected.
Busy drawing-tool behavior and sheet navigation during an approval still need a manual UI check.

After a successful build, verify on a disposable schematic: add and update a resistor,
wire it, delete it, undo/redo each operation, save/reopen, run ERC, reject a stale
snapshot, switch sheets during approval, and try an edit while drawing a wire.
Confirm each batch is one undo entry and manual unsaved edits survive.
