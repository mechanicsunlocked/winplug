# Winplug proof, Windows side. Records which USB devices Plug and Play sees and
# writes each change into the folder this script is in (the shared folder).
#
#   windows-usb.log       one line for each change: ADD, CHG, DEL, with the Windows time
#   windows-present.txt   what is present now; line 1 is a counter that shows the script is alive
#
# Two things besides the recording, so that a test needs no person at Windows:
#   - it puts one file into the Startup folder of this user, so the watcher
#     starts again after each login (winplug-proof-watch.cmd, safe to delete);
#   - it obeys three commands that the Linux side writes into command.txt in
#     the shared folder: restart (restart Windows), stop (end the watcher),
#     remove-autostart (delete the Startup file and end the watcher).
$dir     = $PSScriptRoot
$log     = Join-Path $dir 'windows-usb.log'
$snap    = Join-Path $dir 'windows-present.txt'
$tmp     = Join-Path $dir 'windows-present.tmp'
$cmdf    = Join-Path $dir 'command.txt'
$startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'winplug-proof-watch.cmd'

function Stamp { (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff') }
function Out-Line($text) { Add-Content -Path $log -Value $text -Encoding ascii }

# One watcher at a time.
$mutex = New-Object System.Threading.Mutex($false, 'WinplugProofWatch')
$mine = $false
try { $mine = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $mine = $true }
if (-not $mine) {
  Write-Host 'A watcher runs already. This window closes.'
  Start-Sleep -Seconds 3
  exit
}

$auto = 'no'
try {
  $ps1 = Join-Path $dir 'win-usb-watch.ps1'
  $lines = @(
    '@echo off',
    'rem Made by the winplug proof watcher. Safe to delete.',
    ':wait',
    ('if exist "{0}" goto run' -f $ps1),
    'timeout /t 3 /nobreak >nul',
    'goto wait',
    ':run',
    ('start "Winplug proof watcher" /min powershell -NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $ps1)
  )
  Set-Content -Path $startup -Value $lines -Encoding ascii -ErrorAction Stop
  $auto = 'yes'
} catch {
  Write-Host ('No autostart: {0}' -f $_.Exception.Message)
}

$os = Get-CimInstance Win32_OperatingSystem
Out-Line ("{0} START os={1} build={2} boot={3} autostart={4}" -f (Stamp), $os.Caption, $os.BuildNumber, $os.LastBootUpTime.ToString('yyyy-MM-dd HH:mm:ss'), $auto)
Write-Host 'Winplug proof watcher runs. Keep this window open. Close it to stop.'

$prev = @{}
$beat = 0
while ($true) {
  if (Test-Path $cmdf) {
    $c = ''
    try {
      $c = [string](Get-Content $cmdf -TotalCount 1 -ErrorAction Stop)
      Remove-Item $cmdf -Force -ErrorAction Stop
      $c = $c.Trim()
    } catch { $c = '' }
    if ($c -eq 'restart') {
      Out-Line ('{0} CMD restart: Windows restarts now' -f (Stamp))
      & shutdown.exe /r /t 0 /f
      Start-Sleep -Seconds 120
    } elseif ($c -eq 'stop') {
      Out-Line ('{0} CMD stop: the watcher ends' -f (Stamp))
      exit
    } elseif ($c -eq 'remove-autostart') {
      Remove-Item $startup -Force -ErrorAction SilentlyContinue
      Out-Line ('{0} CMD remove-autostart: Startup file deleted, the watcher ends' -f (Stamp))
      exit
    } elseif ($c) {
      Out-Line ('{0} CMD ignored: {1}' -f (Stamp), $c)
    }
  }
  $cur = @{}
  try {
    Get-CimInstance Win32_PnPEntity -Filter "PNPDeviceID LIKE 'USB%'" -ErrorAction Stop |
      Where-Object { $_.PNPDeviceID -like 'USB\VID_*' } |
      ForEach-Object { $cur[$_.PNPDeviceID] = ('err={0} drv={1} name={2}' -f $_.ConfigManagerErrorCode, $_.Service, $_.Name) }
  } catch {
    Out-Line ('{0} ERROR {1}' -f (Stamp), $_.Exception.Message)
    Start-Sleep -Seconds 2
    continue
  }
  foreach ($k in $cur.Keys) {
    if (-not $prev.ContainsKey($k)) { Out-Line ('{0} ADD {1} {2}' -f (Stamp), $k, $cur[$k]) }
    elseif ($prev[$k] -ne $cur[$k]) { Out-Line ('{0} CHG {1} {2}' -f (Stamp), $k, $cur[$k]) }
  }
  foreach ($k in $prev.Keys) {
    if (-not $cur.ContainsKey($k)) { Out-Line ('{0} DEL {1}' -f (Stamp), $k) }
  }
  $prev = $cur
  $beat++
  $lines = @('{0} beat={1}' -f (Stamp), $beat)
  foreach ($k in ($cur.Keys | Sort-Object)) { $lines += ('{0} {1}' -f $k, $cur[$k]) }
  try {
    Set-Content -Path $tmp -Value $lines -Encoding ascii -ErrorAction Stop
    Move-Item -Path $tmp -Destination $snap -Force -ErrorAction Stop
  } catch {
    Write-Host ('Cannot write to the shared folder: {0}' -f $_.Exception.Message)
  }
  Start-Sleep -Milliseconds 500
}
