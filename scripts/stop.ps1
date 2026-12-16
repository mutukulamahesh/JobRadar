# Stops the worker and dashboard started by start.ps1 (by pid file only; never kills other Python processes).
$root = Split-Path -Parent $PSScriptRoot
$pids = Join-Path $root "data\pids"
foreach ($name in @("worker", "streamlit")) {
    $file = Join-Path $pids "$name.pid"
    if (-not (Test-Path $file)) { Write-Host "$name not running (no pid file)."; continue }
    $procId = [int](Get-Content $file -Raw)
    $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -like "python*") {
        Stop-Process -Id $procId -Force -Confirm:$false
        Write-Host "Stopped $name (pid $procId)."
    } else {
        Write-Host "$name pid $procId is not running."
    }
    Remove-Item $file -Force -Confirm:$false
}
