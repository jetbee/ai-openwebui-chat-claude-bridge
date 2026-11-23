# Check whether the relay process's own token is elevated (see README section 3).
$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*relay.py*' -and $_.Name -like 'python*' } | Select-Object -First 1
if (-not $p) { "relay not running"; exit }
$proc = Get-Process -Id $p.ProcessId
Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;public class TK{[DllImport("advapi32.dll",SetLastError=true)]public static extern bool OpenProcessToken(IntPtr h,uint a,out IntPtr t);[DllImport("advapi32.dll",SetLastError=true)]public static extern bool GetTokenInformation(IntPtr t,int c,out int i,int l,out int r);}' -ErrorAction SilentlyContinue
$t = [IntPtr]::Zero
[void][TK]::OpenProcessToken($proc.Handle, 8, [ref]$t)
$e = 0; $r = 0
[void][TK]::GetTokenInformation($t, 20, [ref]$e, 4, [ref]$r)
"relay pid=$($p.ProcessId) session=$($p.SessionId) elevated=$($e -eq 1)"
