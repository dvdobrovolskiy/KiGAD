param([ValidatePattern('^\d+\.\d+$')][string]$Version = '10.0')
$ErrorActionPreference = 'Stop'
# Both plugins share KiGAD settings; installation needs no API key or paid request.
& (Join-Path $PSScriptRoot 'install.ps1') -Version $Version -SkipKey
& (Join-Path $PSScriptRoot 'install-schematic.ps1') -Version $Version
Write-Host 'Installed PCB and live schematic extensions for the patched full KiCad suite.'
Write-Host 'Launch C:\MEGA\Hobby\kicad\dist\KiCad-full-background\bin\kicad.exe for automatic MCP startup.'
Write-Host 'Enable KiCad IPC API, open KiGAD Schematic, then Settings > Local schematic MCP server.'
Write-Host 'MCP connection shows the local endpoint and client registration command.'
Write-Host 'After restarting the patched KiCad, enabled MCP runs without opening chat. Closing chat keeps it running.'
