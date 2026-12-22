$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    & python -m studio @args
    if ($LASTEXITCODE -ne 0) { throw 'Intelligence Studio failed to start' }
} finally {
    Pop-Location
}
