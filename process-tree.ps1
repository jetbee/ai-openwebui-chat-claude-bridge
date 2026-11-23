# Print the process tree under each running claude.exe (for diagnosing stuck/background work).
$all = Get-CimInstance Win32_Process
$cl = $all | Where-Object { $_.Name -eq 'claude.exe' }
foreach ($c in $cl) {
  "claude pid=$($c.ProcessId) parent=$($c.ParentProcessId)"
  function Kids($id, $d) {
    $all | Where-Object { $_.ParentProcessId -eq $id } | ForEach-Object {
      ("  " * $d) + "- $($_.Name) pid=$($_.ProcessId) start=$($_.CreationDate.ToString('HH:mm:ss')) " +
        ($_.CommandLine -replace '\s+', ' ').Substring(0, [Math]::Min(110, ($_.CommandLine + ' ').Length))
      Kids $_.ProcessId ($d + 1)
    }
  }
  Kids $c.ProcessId 1
}
"now " + (Get-Date -Format HH:mm:ss)
