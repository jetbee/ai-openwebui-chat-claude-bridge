# Rough per-session-tree memory usage, for tuning max_sessions on a constrained machine.
$os = Get-CimInstance Win32_OperatingSystem
"RAM total={0:n1}GB free={1:n1}GB" -f ($os.TotalVisibleMemorySize / 1MB), ($os.FreePhysicalMemory / 1MB)
$ids = @((Get-CimInstance Win32_Process -Filter "Name='claude.exe'").ProcessId)
foreach ($i in $ids) {
  $all = Get-CimInstance Win32_Process
  $set = New-Object System.Collections.ArrayList
  [void]$set.Add($i)
  for ($k = 0; $k -lt $set.Count; $k++) {
    $all | Where-Object { $_.ParentProcessId -eq $set[$k] } | ForEach-Object { [void]$set.Add($_.ProcessId) }
  }
  $ws = (Get-Process -Id $set -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum
  "claude pid=$i tree=$($set.Count) procs ws={0:n0}MB" -f ($ws / 1MB)
}
