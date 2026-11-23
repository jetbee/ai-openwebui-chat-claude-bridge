# Restart the relay running out of this folder. Refuses while BUSY unless -Force.
param([switch]$Force, [string]$TaskName = 'ClaudeRelay')

$status = & (Join-Path $PSScriptRoot 'relay-status.ps1')
"status: $status"
if ($status -like 'BUSY*' -and -not $Force) {
  "REFUSED: relay is busy. Wait, or use -Force only if the user agreed."
  exit 2
}

$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($py) {
  & $py -I -m py_compile (Join-Path $PSScriptRoot 'relay.py')
  if ($LASTEXITCODE -ne 0) { "REFUSED: relay.py has a syntax error. Not restarting."; exit 3 }
}

$here = (Get-Item $PSScriptRoot).FullName
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*relay.py*' -and $_.Name -like 'python*' -and $_.CommandLine -like "*$here\relay.py*" } |
  ForEach-Object { & taskkill /PID $_.ProcessId /T /F | Out-Null }
Start-Sleep 2
Start-ScheduledTask -TaskName $TaskName
Start-Sleep 6
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*relay.py*' -and $_.Name -like 'python*' -and $_.CommandLine -like "*$here\relay.py*" } |
  ForEach-Object { "PROC $($_.Name) pid=$($_.ProcessId)" }
$logFile = Join-Path $PSScriptRoot 'relay.log'
if (Test-Path $logFile) { Get-Content $logFile -Tail 3 }
