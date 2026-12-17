# SPDX-License-Identifier: GPL-3.0-only
# Windows watchdog for the web viewer: restarts it whenever it exits and logs
# to viewer\web.log. Usage (from the repo root or anywhere):
#
#   powershell -File viewer\run_web.ps1 -Port COM58 -HttpPort 8089
param(
    [string]$Port = "COM58",
    [int]$HttpPort = 8089,
    [string]$Bind = "127.0.0.1",
    [int]$RestartDelay = 2
)
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$log = Join-Path $PSScriptRoot "web.log"
Set-Location $root
while ($true) {
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content $log "[$stamp] starting viewer on $Port, http $Bind`:$HttpPort"
    & $py -u "viewer\web.py" --port $Port --http-port $HttpPort --host $Bind *>> $log
    $rc = $LASTEXITCODE
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content $log "[$stamp] viewer exited with code $rc; restarting in $RestartDelay s"
    Start-Sleep $RestartDelay
}
