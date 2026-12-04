param(
    [ValidatePattern('^\d+\.\d+$')][string]$Version = '10.0',
    [string]$Destination = ''
)
$ErrorActionPreference = 'Stop'
if (-not $Destination) {
    $documentsRoot = if ($env:KICAD_DOCUMENTS_HOME) { Join-Path $env:KICAD_DOCUMENTS_HOME 'KiCad' }
                     else { Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'KiCad' }
    $Destination = Join-Path $documentsRoot "$Version/plugins/com.kigad.schematic"
}
if (-not (Test-Path -LiteralPath "$PSScriptRoot\kigad\ipc_proto\schematic\schematic_commands_pb2.py")) {
    throw 'Generate the IPC bindings first; see docs/schematic-live.md.'
}
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
Copy-Item -LiteralPath "$PSScriptRoot\schematic_plugin\plugin.json", "$PSScriptRoot\schematic_plugin\main.py", "$PSScriptRoot\schematic_plugin\background.py", "$PSScriptRoot\schematic_plugin\requirements.txt" -Destination $Destination -Force
Copy-Item -LiteralPath "$PSScriptRoot\kigad" -Destination $Destination -Recurse -Force
Write-Host "Installed KiGAD Schematic in $Destination"
Write-Host 'Use the patched KiCad build, enable the IPC API in Preferences, then reload plugins.'
