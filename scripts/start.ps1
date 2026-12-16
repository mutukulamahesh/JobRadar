# Starts the background worker (scheduler) and the Streamlit dashboard. Safe to run twice.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "Virtual environment missing. Run:  python -m venv .venv ; .venv\Scripts\pip install -r requirements.txt"
    exit 1
}
$pids = Join-Path $root "data\pids"
New-Item -ItemType Directory -Force $pids | Out-Null

function Test-Running($file) {
    if (-not (Test-Path $file)) { return $false }
    $procId = [int](Get-Content $file -Raw)
    return [bool](Get-Process -Id $procId -ErrorAction SilentlyContinue)
}

$workerPid = Join-Path $pids "worker.pid"
if (Test-Running $workerPid) {
    Write-Host "Worker already running (pid $(Get-Content $workerPid -Raw))."
} else {
    # the worker writes its own pid file
    Start-Process -FilePath $py -ArgumentList "-m", "radar.worker" -WorkingDirectory $root -WindowStyle Hidden
    Write-Host "Worker started (log: data\worker.log)."
}

$uiPid = Join-Path $pids "streamlit.pid"
$port = if ($env:RADAR_PORT) { $env:RADAR_PORT } else { "8501" }
if (Test-Running $uiPid) {
    Write-Host "Dashboard already running: http://localhost:$port"
} else {
    $p = Start-Process -FilePath $py -PassThru -WindowStyle Hidden -WorkingDirectory $root `
        -ArgumentList "-m", "streamlit", "run", "app/Home.py", "--server.headless", "true", "--server.port", $port, `
                      "--server.address", "127.0.0.1", "--browser.gatherUsageStats", "false" `
        -RedirectStandardOutput (Join-Path $root "data\streamlit.log") -RedirectStandardError (Join-Path $root "data\streamlit.err.log")
    Set-Content -Path $uiPid -Value $p.Id -Encoding ascii
    Write-Host "Dashboard starting: http://localhost:$port  (local only)"
}
