# One-time setup for the second-instance "safe self-maintenance" pattern (README section 6).
# Registers two tasks: one that starts the maintenance relay at logon, and one
# on-demand task that restarts it (used by request-maint-restart.ps1 so a
# maintenance session never restarts itself from inside its own process tree).
param(
  [string]$UserName = $env:USERNAME,
  [string]$MaintDir = (Join-Path (Split-Path $PSScriptRoot -Parent) 'claude-relay-maint')
)

$user = "$env:COMPUTERNAME\$UserName"
$pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew

$a1 = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$MaintDir\start-maint.ps1`"" `
  -WorkingDirectory $MaintDir
$t1 = New-ScheduledTaskTrigger -AtLogOn -User $user
Register-ScheduledTask -TaskName ClaudeRelayMaint -Action $a1 -Trigger $t1 -Principal $pri -Settings $set -Force | Out-Null

$a2 = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$MaintDir\restart-maint.ps1`""
Register-ScheduledTask -TaskName ClaudeRelayMaintRestart -Action $a2 -Principal $pri -Settings $set -Force | Out-Null

Get-ScheduledTask -TaskName ClaudeRelayMaint, ClaudeRelayMaintRestart | Select-Object TaskName, State | Format-Table | Out-String
