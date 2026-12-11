<#
  Laptop Station for Windows: checks what it needs, builds the laptop's boot files, adds shortcuts.
  Run from the repository folder:   powershell -ExecutionPolicy Bypass -File windows\install.ps1
  Nothing is installed system-wide by this script; winget is only suggested, never run for you.
#>
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
function Say($t) { Write-Host "`n== $t" -ForegroundColor Cyan }

Say 'Checking Python 3.8+ (with tkinter)'
$py = $null
foreach ($c in @('py', 'python')) {
  $cmd = Get-Command $c -ErrorAction SilentlyContinue
  if ($cmd) {
    $exe = & $c -c "import sys, tkinter; print(sys.executable) if sys.version_info >= (3, 8) else None" 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $py = $exe.Trim(); break }
  }
}
if (-not $py) { throw 'Python 3.8 or newer is needed: https://www.python.org/downloads/ (or: winget install Python.Python.3.12)' }
Write-Host "  $py"
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = $py }

Say 'Checking the OpenSSH client (built into Windows 10/11)'
$ssh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
if (-not (Test-Path $ssh)) { throw 'OpenSSH Client is missing: Settings > System > Optional features > Add "OpenSSH Client".' }
Write-Host "  $ssh"

Say 'Checking FFmpeg (for ripping to FLAC and making audio/MP3 CDs)'
if (Get-Command ffmpeg -ErrorAction SilentlyContinue) { Write-Host '  found' }
else { Write-Warning 'FFmpeg not found. CD ripping and burning music need it:  winget install Gyan.FFmpeg' }

Say 'Downloading and building the laptop boot files (tools\setup.py)'
& $py (Join-Path $Repo 'tools\setup.py')
if ($LASTEXITCODE -ne 0) { throw 'setup.py failed (see above).' }

Say 'Adding shortcuts (Start menu + desktop)'
$sh = New-Object -ComObject WScript.Shell
$targets = @((Join-Path ([Environment]::GetFolderPath('Programs')) 'Laptop Station.lnk'),
             (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Laptop Station.lnk'))
foreach ($t in $targets) {
  if ((Test-Path $t) -and ($t -like '*Desktop*')) {
    $old = $sh.CreateShortcut($t)
    if ($old.Arguments -notlike "*$Repo*") { $t = $t -replace 'Laptop Station\.lnk$', 'Laptop Station (lite).lnk' }
  }
  $l = $sh.CreateShortcut($t)
  $l.TargetPath = $pyw
  $l.Arguments = '"' + (Join-Path $Repo 'laptop_station.pyw') + '"'
  $l.WorkingDirectory = $Repo
  $l.IconLocation = "$env:SystemRoot\System32\imageres.dll,25"
  $l.Description = 'Run an old diskless laptop as a CD/DVD and floppy station'
  $l.Save()
  Write-Host "  $t"
}
Say 'Done'
Write-Host 'Start "Laptop Station", pick the wired port the laptop is cabled to, click Start laptop.'
Write-Host 'The app asks for Administrator rights each time (it changes that port''s network settings for the session).'
