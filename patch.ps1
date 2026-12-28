# Windows launcher for scripts/patch.py.
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = $null
$PythonPrefix = @()

function Find-CompatiblePython {
    $venvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython) {
        & $venvPython -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $script:PythonExe = $venvPython
            $script:PythonPrefix = @()
            return $true
        }
    }
    $candidates = @(
        @{ Command = "py"; Prefix = @("-3") },
        @{ Command = "python"; Prefix = @() },
        @{ Command = "python3"; Prefix = @() }
    )
    foreach ($candidate in $candidates) {
        $resolved = Get-Command $candidate.Command -ErrorAction SilentlyContinue
        if ($null -eq $resolved) {
            continue
        }
        $prefix = $candidate.Prefix
        & $resolved.Source @prefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $script:PythonExe = $resolved.Source
            $script:PythonPrefix = $prefix
            return $true
        }
    }
    return $false
}

if (-not (Find-CompatiblePython)) {
    [Console]::Error.WriteLine("Python 3.11+ is required. Install it, restart the terminal, and rerun patch.")
    exit 1
}

$PatchScript = Join-Path $RepoRoot "scripts\patch.py"
& $PythonExe @PythonPrefix $PatchScript @args
exit $LASTEXITCODE
