# Dismiss any stuck UAC consent prompts (run from an elevated/remote shell).
# See README section 3 for why these can pile up on a disconnected session.
Get-Process consent -ErrorAction SilentlyContinue | ForEach-Object {
  try { Stop-Process -Id $_.Id -Force -ErrorAction Stop; "killed $($_.Id)" } catch { "FAIL $($_.Id): $($_.Exception.Message)" }
}
Start-Sleep 2
$c = Get-Process consent -ErrorAction SilentlyContinue
"remaining: " + @($c).Count
