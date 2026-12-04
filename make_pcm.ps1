# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

<#
.SYNOPSIS
  Builds dist\KiGAD-<version>-pcm.zip - a package for KiCad's Plugin and Content Manager
  (Plugin and Content Manager > Install from File...).

.DESCRIPTION
  Like the FreeGAD / AutoGAD installer builds, every build gets a newer version: the patch number in
  version.txt is incremented (unless -NoBump) and stamped into kigad\__init__.py.
  Archive layout (KiCad's addon format): plugins\ (the Python package), resources\icon.png, metadata.json.
#>
[CmdletBinding()]
param([switch]$NoBump)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$version = (Get-Content version.txt -Raw).Trim()
if (-not $NoBump) {
    $p = $version.Split('.')
    $version = '{0}.{1}.{2}' -f $p[0], $p[1], ([int]$p[2] + 1)
    Set-Content -Path version.txt -Value $version -Encoding ascii
}
$init = Join-Path $root 'kigad\__init__.py'
(Get-Content $init -Raw) -replace '__version__ = ".*"', ('__version__ = "{0}"' -f $version) | Set-Content $init -NoNewline -Encoding utf8
Write-Host "Building KiGAD PCM package version $version" -ForegroundColor Cyan

$stage = Join-Path $root 'dist\pcm'
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force -Path (Join-Path $stage 'plugins'), (Join-Path $stage 'resources') | Out-Null
Copy-Item -Recurse -Force (Join-Path $root 'kigad\*') (Join-Path $stage 'plugins')
Copy-Item -Force (Join-Path $root 'LICENSE') (Join-Path $stage 'plugins')
Get-ChildItem -Path $stage -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
Copy-Item -Force (Join-Path $root 'kigad\resources\kigad_64.png') (Join-Path $stage 'resources\icon.png')

$metadata = [ordered]@{
    '$schema'        = 'https://go.kicad.org/pcm/schemas/v1'
    name             = 'KiGAD - AI assistant'
    description      = 'AI assistant in the PCB editor: sees the board and its schematic and designs with you.'
    description_full = "A chat panel inside the PCB editor, backed by Claude (Anthropic API) or any OpenAI-compatible API with your own key. " +
                       "The model sees the board and the project's schematic (components, pins, nets, the sheets as images) and can update the PCB from the " +
                       "schematic, draw the outline, place footprints, route (by hand or with the built-in grid autorouter), add zones and run DRC. " +
                       "Every edit asks for confirmation and is a normal undo step. Persistent memory per board and per user, prompt caching, and the cost of every answer shown in the chat."
    identifier       = 'com.dobrovolskiy.kigad'
    type             = 'plugin'
    author           = [ordered]@{ name = 'Dmitriy Dobrovolskiy'; contact = [ordered]@{ web = 'https://dobrovolskiy.com' } }
    license          = 'AGPL-3.0'
    resources        = [ordered]@{ homepage = 'https://github.com/dvdobrovolskiy/KiGAD' }
    tags             = @('ai', 'assistant', 'claude', 'autorouter', 'placement', 'drc')
    versions         = @([ordered]@{ version = $version; status = 'stable'; kicad_version = '9.0' })
}
$metadata | ConvertTo-Json -Depth 6 | Set-Content -Path (Join-Path $stage 'metadata.json') -Encoding utf8

$zip = Join-Path $root "dist\KiGAD-$version-pcm.zip"
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zip
Remove-Item -Recurse -Force $stage
Write-Host "Package built: $zip" -ForegroundColor Green
Write-Host "Install it in KiCad: Plugin and Content Manager > Install from File..." -ForegroundColor Gray
