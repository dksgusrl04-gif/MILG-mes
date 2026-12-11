$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location (Join-Path $repoRoot 'ai')
try {
    python -X utf8 -m mlng_ai.reliability_check
    if ($LASTEXITCODE -ne 0) { throw 'Reliability checks failed. Inspect ai/reports/reliability/test-log.txt' }
} finally {
    Pop-Location
}
