param([string]$MemoryRoot, [string]$ProjectRoot)
$pyw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if (-not $pyw) { throw "pythonw not found in PATH -- edit this script to point at it directly" }
Set-Location $PSScriptRoot
if (-not $MemoryRoot) { $MemoryRoot = Join-Path $HOME 'agent-memory-maint' }
if (-not $ProjectRoot) { $ProjectRoot = Join-Path $HOME 'agent-project-maint' }
& $pyw -I (Join-Path $PSScriptRoot 'relay.py') --memory-root $MemoryRoot --project-root $ProjectRoot
