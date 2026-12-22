# Installs only the Studio launcher and its independent Codex MCP entry.
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = (Get-Command python -ErrorAction Stop).Source
$codex = Get-Command codex -ErrorAction Stop
$pathDir = Join-Path $env:APPDATA 'npm'
if (!(Test-Path -LiteralPath $pathDir -PathType Container) -or !(($env:Path -split ';') -contains $pathDir)) {
    throw 'The existing npm user command directory is not on PATH. Use the absolute studio.ps1 path instead.'
}
$shim = Join-Path $pathDir 'istudio.ps1'
$launcher = Join-Path $root 'studio.ps1'
$bridge = Join-Path $root 'studio/mcp.py'
$body = "& '" + $launcher.Replace("'","''") + "' @args" + [Environment]::NewLine
if ((Test-Path -LiteralPath $shim) -and [IO.File]::ReadAllText($shim) -ne $body) {
    throw 'An existing istudio command was found. It was not overwritten.'
}
$config = Join-Path $env:USERPROFILE '.codex/config.toml'
# Only inspect the configured Studio entry, not other providers or their keys.
$existing = & $python -c 'import pathlib,tomllib; p=pathlib.Path.home()/".codex"/"config.toml"; d=tomllib.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else {}; print("present" if "intelligence-studio" in d.get("mcp_servers",{}) else "absent")'
if ($LASTEXITCODE -ne 0) { throw 'Could not verify Codex MCP configuration.' }
if ($existing -eq 'present') {
    throw 'An intelligence-studio MCP entry already exists. It was not overwritten; check it before installing again.'
}
& $codex mcp add intelligence-studio -- $python -u $bridge
if ($LASTEXITCODE -ne 0) { throw 'Could not register the Studio MCP server.' }
if (!(Test-Path -LiteralPath $shim)) {
    [IO.File]::WriteAllText($shim,$body,[Text.UTF8Encoding]::new($false))
}
Write-Output 'Installed: istudio web; Codex MCP: intelligence-studio. Start Studio first and open a fresh Codex session.'
