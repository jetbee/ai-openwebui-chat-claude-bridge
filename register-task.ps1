# One-time setup: register a scheduled task that starts the relay at logon.
# Run this from an elevated shell. See README section 3 for why RunLevel Highest is used.
param([string]$TaskName = 'ClaudeRelay', [string]$UserName = $env:USERNAME)

$user = "$env:COMPUTERNAME\$UserName"
$act = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PSScriptRoot\start-relay.ps1`"" `
  -WorkingDirectory $PSScriptRoot
$trg = New-ScheduledTaskTrigger -AtLogOn -User $user
$pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Principal $pri -Settings $set -Force | Out-Null
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-Table | Out-String
