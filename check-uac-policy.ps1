# Check UAC policy and the scheduled task's RunLevel (see README section 3).
param([string]$TaskName = 'ClaudeRelay')
"current user admin: " + ((net localgroup Administrators) -match $env:USERNAME)
"this shell elevated: " + ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
"EnableLUA/ConsentPromptBehaviorAdmin/PromptOnSecureDesktop:"
Get-ItemProperty HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System | Select-Object EnableLUA, ConsentPromptBehaviorAdmin, PromptOnSecureDesktop | Format-List | Out-String
"task runlevel: " + (Get-ScheduledTask $TaskName -ErrorAction SilentlyContinue).Principal.RunLevel
