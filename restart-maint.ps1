# Stop and start the MAINTENANCE relay. Meant to run from the on-demand task
# ClaudeRelayMaintRestart (outside the maintenance relay's own process tree) --
# see request-maint-restart.ps1 and README section 6.
param([string]$MaintDir = $PSScriptRoot)
Start-Sleep 3
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*$MaintDir\relay.py*" -and $_.Name -like 'python*' } |
  ForEach-Object { & taskkill /PID $_.ProcessId /T /F | Out-Null }
Start-Sleep 2
Start-ScheduledTask -TaskName ClaudeRelayMaint
