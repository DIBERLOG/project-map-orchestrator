# Launch Studio from any folder with the full path, or use the installed user shim.
param(
    [ValidateSet('web')][string]$Mode = 'web',
    [Parameter(ValueFromRemainingArguments=$true)][string[]]$Extra
)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    & python -m studio @Extra
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}
