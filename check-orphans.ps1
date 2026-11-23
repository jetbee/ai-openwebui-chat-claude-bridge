# List claude.exe processes whose parent process is no longer alive -- a sign
# something was killed without taskkill /T (see README section 3).
$relay = Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -like '*relay.py*' }
"relay pid(s): " + (($relay | Select-Object -ExpandProperty ProcessId) -join ', ')
Get-CimInstance Win32_Process -Filter "Name='claude.exe'" | ForEach-Object {
  $alive = [bool](Get-Process -Id $_.ParentProcessId -ErrorAction SilentlyContinue)
  $nm = if ($_.CommandLine -match '--name (\S+)') { $Matches[1] } else { '?' }
  "claude pid=$($_.ProcessId) parent=$($_.ParentProcessId) parentAlive=$alive name=$nm created=$($_.CreationDate.ToString('HH:mm:ss'))"
}
