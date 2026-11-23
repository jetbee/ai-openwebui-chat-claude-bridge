# Update the frozen copy used by the MAINTENANCE relay from a git ref of this repo.
# Default ref is the tag "stable". Does NOT restart the maintenance relay;
# run request-maint-restart.ps1 after. See README section 6.
param(
  [string]$Ref = 'stable',
  [string]$SrcDir = $PSScriptRoot,
  [string]$DstDir = (Join-Path (Split-Path $PSScriptRoot -Parent) 'claude-relay-maint')
)

$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw "python not found in PATH" }

New-Item -ItemType Directory -Force $DstDir | Out-Null
$tmp = Join-Path $DstDir 'relay.py.new'
# cmd redirection keeps the raw UTF-8 bytes (PowerShell pipes would re-decode them and garble non-ASCII text)
cmd /c "git -C `"$SrcDir`" show ${Ref}:relay.py > `"$tmp`""
& $py -I -m py_compile $tmp
if ($LASTEXITCODE -ne 0) { Remove-Item $tmp -Force; "REFUSED: $Ref has a syntax error"; exit 3 }
Move-Item -Force $tmp (Join-Path $DstDir 'relay.py')
Copy-Item -Force (Join-Path $SrcDir 'maint-config.json') (Join-Path $DstDir 'config.json') -ErrorAction SilentlyContinue
"maint relay.py updated from $Ref ($(& git -C $SrcDir rev-parse --short $Ref))"
