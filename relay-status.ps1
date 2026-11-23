# Print BUSY or IDLE for the relay running out of this folder.
# BUSY = a claude.exe spawned by this relay has a non-conhost descendant
#        (installer, build, subagent shell...), or relay.log was written
#        within the last 25 seconds.
$all = Get-CimInstance Win32_Process
$here = (Get-Item $PSScriptRoot).FullName
$relay = @($all | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*relay.py*' -and $_.CommandLine -like "*$here\relay.py*" })
if (-not $relay.Count) { "DOWN (relay not running)"; exit 0 }

function Descendants($id) {
  foreach ($k in ($all | Where-Object ParentProcessId -eq $id)) { $k; Descendants $k.ProcessId }
}

$busy = $false
$why = @()
foreach ($p in $relay) {
  foreach ($d in (Descendants $p.ProcessId)) {
    if ($d.Name -eq 'claude.exe') {
      foreach ($k in (Descendants $d.ProcessId)) {
        if ($k.Name -ne 'conhost.exe') { $busy = $true; $why += "$($k.Name) pid=$($k.ProcessId)" }
      }
    }
  }
}

$logFile = Join-Path $PSScriptRoot 'relay.log'
if (Test-Path $logFile) {
  $age = ((Get-Date) - (Get-Item $logFile).LastWriteTime).TotalSeconds
  if ($age -lt 25) { $busy = $true; $why += "log written $([int]$age)s ago" }
}

if ($busy) { "BUSY: " + ($why -join ', ') } else { "IDLE" }
