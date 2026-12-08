$pluginRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $pluginRoot "src"
$env:AUTOHARNESS_RUNTIME = "codex"
if (-not $env:AUTOHARNESS_GLOBAL_ROOT) { $env:AUTOHARNESS_GLOBAL_ROOT = Join-Path $HOME ".agents" }
if (-not $env:AUTOHARNESS_PROJECT_DIR) { $env:AUTOHARNESS_PROJECT_DIR = ".agents" }
if (-not $env:AUTOHARNESS_GRADUATION_SUSPENDED) { $env:AUTOHARNESS_GRADUATION_SUSPENDED = "1" }
if (-not $env:AUTOHARNESS_CHILD_ISOLATION) { $env:AUTOHARNESS_CHILD_ISOLATION = "1" }

$launcher = Get-Command py -ErrorAction SilentlyContinue
if ($launcher) {
    & $launcher.Source -3 -m autoharness.hook.codex_dispatch
    exit $LASTEXITCODE
}

$python = Get-Command python -ErrorAction SilentlyContinue
if ($python) {
    & $python.Source -m autoharness.hook.codex_dispatch
    exit $LASTEXITCODE
}

[Console]::Error.WriteLine("autoharness: install Python 3.11+ and make the 'py' launcher or 'python' command available")
exit 0
