# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

<#
.SYNOPSIS
  Installs (or removes) the KiGAD plugin for the KiCad PCB editor and stores the API key (Anthropic or OpenAI-compatible).

.DESCRIPTION
  Copies the plugin to <Documents>\KiCad\<version>\scripting\plugins\kigad for every KiCad version found
  (9.0, 10.0 ...) - the per-user folder the PCB editor scans for action plugins at start-up. Then, if no key is
  stored yet, prompts for an API key, verifies it against the API, and saves it encrypted (Windows DPAPI, current
  user only) in %APPDATA%\KiGAD\config.json. Two providers share that file: Anthropic (apiKeyEnc) and any
  OpenAI-compatible API (openaiApiKeyEnc, openaiBaseUrl - OpenAI, OpenRouter, ...); "provider" selects the active one.
  A key already stored for FreeGAD or AutoGAD is picked up automatically by the plugin on its first run.

.EXAMPLE
  pwsh -File install.ps1                     # install, prompt for the key if none is stored anywhere
  pwsh -File install.ps1 -SkipKey            # install without touching the key
  pwsh -File install.ps1 -Version 10.0       # only this KiCad version
  pwsh -File install.ps1 -SetKey             # only change the stored API key (no install)
  pwsh -File install.ps1 -ApiKey sk-ant-...  # non-interactive Anthropic key
  pwsh -File install.ps1 -SetKey -ApiKey sk-ant-... -WorkspaceId wrkspc_...   # a key that works in several workspaces
  pwsh -File install.ps1 -SetKey -Provider openai -BaseUrl https://openrouter.ai/api/v1 -ApiKey sk-or-...
  pwsh -File install.ps1 -Uninstall          # remove the plugin (keeps config + memory unless -Purge)
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [switch]$SetKey,
    [switch]$SkipKey,
    [string]$ApiKey,
    [ValidateSet('anthropic', 'openai')]
    [string]$Provider,        # which API the key is for (default: the configured one, else anthropic)
    [string]$BaseUrl,         # OpenAI-compatible base URL, e.g. https://openrouter.ai/api/v1
    [string]$WorkspaceId,     # Anthropic workspace (wrkspc_...) - only for keys not scoped to one workspace
    [string]$Version,         # KiCad version folder, e.g. 10.0 (default: every version found)
    [switch]$RemoveKey,
    [switch]$Purge            # with -Uninstall: also delete %APPDATA%\KiGAD (config, key, memory, history)
)

$ErrorActionPreference = 'Stop'

$root       = Split-Path -Parent $MyInvocation.MyCommand.Path
$appDir     = Join-Path $env:APPDATA 'KiGAD'
$configPath = Join-Path $appDir 'config.json'
$kicadDocs  = if ($env:KICAD_DOCUMENTS_HOME) { Join-Path $env:KICAD_DOCUMENTS_HOME 'KiCad' }
              else { Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'KiCad' }

function Write-Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }
function Write-Ok  ($msg) { Write-Host "   $msg" -ForegroundColor Green }
function Write-Info($msg) { Write-Host "   $msg" -ForegroundColor Gray }

# KiCad version folders to install into: the one asked for, else every <Documents>\KiCad\<n.n> that exists,
# else the versions installed under Program Files (their folders are created).
function Get-PluginDirs {
    $versions = @()
    if ($Version) { $versions = @($Version) }
    else {
        if (Test-Path $kicadDocs) {
            $versions = @(Get-ChildItem $kicadDocs -Directory | Where-Object { $_.Name -match '^\d+\.\d+$' } |
                          ForEach-Object { $_.Name })
        }
        if (-not $versions) {
            $versions = @(Get-ChildItem "$env:ProgramFiles\KiCad" -Directory -ErrorAction SilentlyContinue |
                          Where-Object { $_.Name -match '^\d+\.\d+$' } | ForEach-Object { $_.Name })
        }
    }
    # Developed and tested on KiCad 10; KiCad 9 has the same scripting API. Older versions are skipped.
    $versions | Where-Object { [double]::Parse($_, [Globalization.CultureInfo]::InvariantCulture) -ge 9 } |
        ForEach-Object { Join-Path $kicadDocs "$_\scripting\plugins\kigad" }
}

# ---------------------------------------------------------------- DPAPI helper
# Same blob format the plugin's dpapi.py reads: base64(CryptProtectData(utf8 key)).
Add-Type -Namespace KiGadSetup -Name Dpapi -MemberDefinition @'
    [StructLayout(LayoutKind.Sequential)]
    private struct DATA_BLOB { public int cbData; public IntPtr pbData; }

    [DllImport("crypt32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CryptProtectData(ref DATA_BLOB pDataIn, string szDataDescr,
        IntPtr pOptionalEntropy, IntPtr pvReserved, IntPtr pPromptStruct, int dwFlags, out DATA_BLOB pDataOut);

    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr hMem);

    public static string Protect(string plainText)
    {
        byte[] input = System.Text.Encoding.UTF8.GetBytes(plainText);
        DATA_BLOB inBlob = new DATA_BLOB();
        inBlob.cbData = input.Length;
        inBlob.pbData = Marshal.AllocHGlobal(input.Length);
        Marshal.Copy(input, 0, inBlob.pbData, input.Length);
        DATA_BLOB outBlob;
        try
        {
            if (!CryptProtectData(ref inBlob, null, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, 0, out outBlob))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        }
        finally { Marshal.FreeHGlobal(inBlob.pbData); }
        byte[] output = new byte[outBlob.cbData];
        Marshal.Copy(outBlob.pbData, output, 0, outBlob.cbData);
        LocalFree(outBlob.pbData);
        return System.Convert.ToBase64String(output);
    }
'@

# ---------------------------------------------------------------- config helpers
function Read-Config {
    if (Test-Path $configPath) {
        try { return (Get-Content $configPath -Raw | ConvertFrom-Json -AsHashtable) } catch { }
    }
    return @{}
}

function Write-Config($cfg) {
    New-Item -ItemType Directory -Force -Path $appDir | Out-Null
    $defaults = [ordered]@{
        provider = 'anthropic'; apiKeyEnc = ''; workspaceId = ''; model = 'claude-opus-5-5'
        openaiApiKeyEnc = ''; openaiModel = 'gpt-5'; openaiBaseUrl = 'https://api.openai.com/v1'
        maxTokens = 32000; effort = 'high'; fallbacks = $true; autoApprove = $false
        cacheTtl = '5m'; showThinking = $true; scriptTimeout = 120; dockPanel = $true
    }
    foreach ($k in $defaults.Keys) { if (-not $cfg.ContainsKey($k)) { $cfg[$k] = $defaults[$k] } }
    $cfg.Remove('apiKey')      # never leave a plain-text key behind
    $cfg | ConvertTo-Json -Depth 5 | Set-Content -Path $configPath -Encoding UTF8
}

function Get-ActiveProvider {
    $cfg = Read-Config
    if ($cfg.ContainsKey('provider') -and $cfg['provider'] -eq 'openai') { 'openai' } else { 'anthropic' }
}

function Get-KeyField($provider) { if ($provider -eq 'openai') { 'openaiApiKeyEnc' } else { 'apiKeyEnc' } }

function Test-KeyStored($provider) {
    $cfg = Read-Config
    $f = Get-KeyField $provider
    return ($cfg.ContainsKey($f) -and $cfg[$f])
}

# A key stored for the sister plugins is reused by KiGAD on its first run (same DPAPI format, same user).
function Test-SisterKey($provider) {
    $f = Get-KeyField $provider
    foreach ($app in 'FreeGAD', 'AutoGAD') {
        $p = Join-Path $env:APPDATA "$app\config.json"
        if (Test-Path $p) {
            try { $c = Get-Content $p -Raw | ConvertFrom-Json -AsHashtable; if ($c[$f]) { return $app } } catch { }
        }
    }
    return $null
}

# Remove one provider's key, or both when no provider is given.
function Remove-StoredKey([string]$provider) {
    $cfg = Read-Config
    if ($cfg.Count -eq 0) { Write-Info "No config file at $configPath"; return }
    if ($provider) { $cfg.Remove((Get-KeyField $provider)) } else { $cfg.Remove('apiKeyEnc'); $cfg.Remove('openaiApiKeyEnc') }
    $cfg.Remove('apiKey')
    Write-Config $cfg
    Write-Ok 'Stored API key removed.'
}

# Cheap key check against GET /models - costs no tokens.
function Test-ApiKey([string]$key, [string]$provider, [string]$baseUrl) {
    if ($provider -eq 'openai') {
        $uri = $baseUrl.Trim().TrimEnd('/') + '/models'
        $headers = @{ 'Authorization' = "Bearer $key" }
    } else {
        $uri = 'https://api.anthropic.com/v1/models?limit=1'
        $headers = @{ 'x-api-key' = $key; 'anthropic-version' = '2023-06-01' }
        if ($script:WorkspaceId) { $headers['anthropic-workspace-id'] = $script:WorkspaceId.Trim() }
    }
    try {
        $null = Invoke-RestMethod -Uri $uri -Method Get -TimeoutSec 20 -Headers $headers
        return $true
    } catch {
        $code = $null
        try { $code = [int]$_.Exception.Response.StatusCode } catch { }
        if ($code -eq 401 -or $code -eq 403) { Write-Warning "API key rejected (HTTP $code)."; return $false }
        if ($code -eq 400 -and "$($_.ErrorDetails.Message)" -match 'workspace') {
            Write-Warning 'This key is not tied to one workspace: pass -WorkspaceId wrkspc_... (Claude Console > Settings > Workspaces, column ID) or create a key scoped to a single workspace.'
            return $false
        }
        Write-Warning "Could not verify the key ($($_.Exception.Message)); saving anyway."
        return $true
    }
}

function Set-StoredKey {
    param([string]$Key)
    if (-not $script:Provider) {
        $cur = Get-ActiveProvider
        $ans = Read-Host "   Provider - [A]nthropic (Claude) or [O]penAI-compatible (OpenAI, OpenRouter, ...) [current: $cur]"
        $script:Provider = if ($ans -match '^[Oo]') { 'openai' } elseif ($ans -match '^[Aa]') { 'anthropic' } else { $cur }
    }
    if ($script:Provider -eq 'openai' -and -not $script:BaseUrl) {
        $cfg = Read-Config
        $def = if ($cfg.ContainsKey('openaiBaseUrl') -and $cfg['openaiBaseUrl']) { $cfg['openaiBaseUrl'] } else { 'https://api.openai.com/v1' }
        $ans = Read-Host "   Base URL (OpenAI: https://api.openai.com/v1, OpenRouter: https://openrouter.ai/api/v1) [$def]"
        $script:BaseUrl = if ($ans) { $ans.Trim() } else { $def }
    }
    if (-not $Key) {
        $secure = Read-Host -Prompt "   $($script:Provider) API key" -AsSecureString
        $Key = [Runtime.InteropServices.Marshal]::PtrToStringUni(
            [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure))
    }
    $Key = $Key.Trim()
    if (-not $Key) { Write-Info 'No key entered; skipped. Use Settings in the KiGAD panel later.'; return }
    if (-not (Test-ApiKey $Key $script:Provider $script:BaseUrl)) {
        $ans = Read-Host '   Save it anyway? [y/N]'
        if ($ans -notmatch '^[Yy]') { return }
    }
    $cfg = Read-Config
    $cfg[(Get-KeyField $script:Provider)] = [KiGadSetup.Dpapi]::Protect($Key)
    $cfg['provider'] = $script:Provider
    $cfg.Remove('keysImportedFrom')
    if ($script:Provider -eq 'openai' -and $script:BaseUrl) { $cfg['openaiBaseUrl'] = $script:BaseUrl.TrimEnd('/') }
    if ($script:Provider -ne 'openai' -and $script:WorkspaceId) { $cfg['workspaceId'] = $script:WorkspaceId.Trim() }
    Write-Config $cfg
    Write-Ok "$($script:Provider) API key saved (encrypted) to $configPath"
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
    Write-Step 'Removing KiGAD'
    $removed = $false
    foreach ($dir in Get-PluginDirs) {
        if (Test-Path $dir) { Remove-Item -Recurse -Force $dir; Write-Ok "Removed $dir"; $removed = $true }
    }
    if (-not $removed) { Write-Info 'Plugin folder not present.' }
    if ($Purge) { if (Test-Path $appDir) { Remove-Item -Recurse -Force $appDir; Write-Ok "Removed $appDir" } }
    elseif ($RemoveKey) { Remove-StoredKey $Provider }
    else { Write-Info "Kept $appDir (config, keys, memory, history). Add -Purge to delete it." }
    Write-Host "`nDone. Restart KiCad." -ForegroundColor Cyan
    return
}

# ---------------------------------------------------------------- key only
if ($SetKey) {
    Write-Step 'API key'
    if ($RemoveKey) { Remove-StoredKey $Provider } else { Set-StoredKey -Key $ApiKey }
    return
}

# ---------------------------------------------------------------- install
Write-Step 'Installing the KiGAD plugin'
$dirs = @(Get-PluginDirs)
if (-not $dirs) {
    throw "No KiCad 9 / 10 found: neither $kicadDocs\<version> nor $env:ProgramFiles\KiCad\<version> exists. Use -Version 10.0 to force."
}
$src = Join-Path $root 'kigad'
foreach ($dir in $dirs) {
    if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Copy-Item -Recurse -Force (Join-Path $src '*') $dir
    Copy-Item -Force (Join-Path $root 'LICENSE') $dir
    Get-ChildItem -Path $dir -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
    Write-Ok "Copied to $dir"
}

if (-not $SkipKey) {
    Write-Step 'API key'
    $active = if ($Provider) { $Provider } else { Get-ActiveProvider }
    $sister = Test-SisterKey $active
    if ($ApiKey) { Set-StoredKey -Key $ApiKey }
    elseif (Test-KeyStored $active) { Write-Info "A $active key is already stored; run with -SetKey to replace it." }
    elseif ($sister -and -not (Test-Path $configPath)) {
        Write-Info "KiGAD will reuse the $active key you stored for $sister. Run with -SetKey to store a different one."
    }
    elseif (($active -eq 'openai' -and $env:OPENAI_API_KEY) -or ($active -ne 'openai' -and $env:ANTHROPIC_API_KEY)) {
        Write-Info 'An API key environment variable is set; it will be used. Run -SetKey to store one instead.'
    }
    else { Set-StoredKey }
}

Write-Host "`nDone. Restart KiCad, open the PCB editor and click the KiGAD button on the top toolbar" -ForegroundColor Cyan
Write-Host "(or Tools > External Plugins > KiGAD - AI assistant)." -ForegroundColor Cyan
