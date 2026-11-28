# ecsmount.ps1 - S5 box-side single mount guardian (design 3.3 / 3.5 / 5.1).
# IDENTICAL on all three boxes (same sha256). Runs as SYSTEM via \EcsMount
# (BootTrigger, PT0S, IgnoreNew, RestartOnFailure 999 x PT1M).
# One rclone mount child per box: pc:/D:/<workspace> -> C:\<workspace>,
# read-only, vfs-cache full 4G, volname PC_WebArch. Port comes from the
# box-local SYSTEM rclone.conf [pc] section (never hardcoded here).
# Contract (design 3.5):
#   1 single instance via Global\EcsMountGuard mutex; second instance exits
#     0 silently (no log). ecsmount.lock is a 0-byte marker file.
#   2 fail-closed precheck: rclone.exe sha16, conf four keys, key file,
#     WinFsp driver Running. Any miss => PRECHK-FAIL + exit 1.
#   3 mount point via [IO.Directory]::Exists only (Test-Path can throw on a
#     dead reparse point): ABSENT=>create, REPARSE=>adopt/health (never
#     remount), PLAIN empty=>mount, PLAIN non-empty=>BLOCKER + exit 1.
#     This script NEVER cleans a non-empty mount point itself.
#   4 rclone child of this script; stdout/stderr drained async into the
#     guardian log (first-screen capture); rclone diagnostics additionally
#     go to rclone.log via --log-file.
#   5 readiness: poll REPARSE up to 90s, else MOUNT-TIMEOUT + exit 1.
#   6 selfcheck against design 6.0 PC truth (bytes/mtime/first16hex/sha16/
#     parentEntries + rootEntries-all + rootNameSig); mismatch => exit 1.
#     rootEntries-all and rootEntries-visible are BOTH logged (6.0 warning).
#   7 resident loop 30s: child alive + REPARSE; on failure kill child, wait
#     for unmount, backoff 10->20->40->...->300s + jitter, remount + recheck.
#   8 log rolling 4MB x 3 (ecsmount.log on write; rclone.log only while
#     rclone is stopped, before a (re)mount).
#   9 no IEX / no hardcoded secrets / no TLS bypass / ASCII only. Chinese
#     path built from [char] codes. Helpers mirror s01b-inventory2.ps1.
$ErrorActionPreference = 'Continue'
$base     = 'C:\ProgramData\ecsmount'
$cn       = -join [char[]](0x7F51, 0x7AD9, 0x67B6, 0x6784, 0x8BBE, 0x8BA1)
$mp       = 'C:\' + $cn
$remote   = 'pc:/D:/' + $cn
$rcloneExe = 'C:\mnt\rclone\rclone.exe'
$rcloneSha = 'acd80683e23151e9'
$conf     = 'C:\Windows\system32\config\systemprofile\AppData\Roaming\rclone\rclone.conf'
$log      = Join-Path $base 'ecsmount.log'
$rlog     = Join-Path $base 'rclone.log'
$cacheDir = Join-Path $base 'rc-cache'
# design 6.0 sole truth baseline (PC local read, 2026-11-28 09:57 -- re-registered after
# ta_config.json went 3.12.0 -> 3.13.0; the 2026-11-20 pin made every remount fail closed)
$expBytes = 8005
$expMtime = '2026-11-25 11:03:40'
$expHex   = '7b0a20202276657273696f6e223a2022'
$expSha   = '34f2dd72763967f9'
$expParent = 17
$expRootAll = 241
$expRootSig = 783472966

function Esc-Text([string]$s) {
  if ([string]::IsNullOrEmpty($s)) { return '' }
  $sb = New-Object System.Text.StringBuilder
  foreach ($ch in $s.ToCharArray()) {
    $code = [int]$ch
    if (($code -ge 32) -and ($code -le 126)) { [void]$sb.Append($ch) } else { [void]$sb.Append('\u' + $code.ToString('x4')) }
  }
  return $sb.ToString()
}

function Sha16([string]$p) {
  try {
    $sh = [Security.Cryptography.SHA256]::Create()
    $fs = [IO.File]::Open($p, 'Open', 'Read', 'ReadWrite')
    $h = $sh.ComputeHash($fs); $fs.Close()
    return ((-join ($h | ForEach-Object { $_.ToString('x2') })).Substring(0, 16))
  } catch { return 'ERR' }
}

function Get-NameSig([string[]]$names) {
  $sig = 0
  foreach ($nm in $names) {
    $h = 0
    foreach ($ch in $nm.ToCharArray()) { $h = ($h * 31 + [int]$ch) % 1000000007 }
    $sig = ($sig * 37 + $h) % 1000000007
  }
  return $sig
}

function Probe-Dir([string]$p) {
  if (-not [IO.Directory]::Exists($p)) { return 'ABSENT' }
  $di = [IO.DirectoryInfo]::new($p)
  $rp = 'PLAIN'
  if (($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { $rp = 'REPARSE' }
  $n = -1
  try { $n = @([IO.Directory]::GetFileSystemEntries($p)).Count } catch { $n = -2 }
  return ($rp + ' entries=' + $n)
}

function Write-MLog([string]$msg) {
  try {
    if (-not [IO.Directory]::Exists($base)) { [void][IO.Directory]::CreateDirectory($base) }
    if ([IO.File]::Exists($log) -and ([IO.FileInfo]::new($log)).Length -gt 4194304) {
      $l1 = "$log.1"; $l2 = "$log.2"
      if ([IO.File]::Exists($l2)) { [IO.File]::Delete($l2) }
      if ([IO.File]::Exists($l1)) { [IO.File]::Move($l1, $l2) }
      [IO.File]::Move($log, $l1)
    }
    $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg
    [IO.File]::AppendAllText($log, $line + "`r`n", [Text.Encoding]::ASCII)
  } catch { }
}

function Rotate-RcloneLog {
  # Only called while no rclone child holds the file (startup / pre-remount).
  try {
    if ([IO.File]::Exists($rlog) -and ([IO.FileInfo]::new($rlog)).Length -gt 4194304) {
      $l1 = "$rlog.1"; $l2 = "$rlog.2"
      if ([IO.File]::Exists($l2)) { [IO.File]::Delete($l2) }
      if ([IO.File]::Exists($l1)) { [IO.File]::Move($l1, $l2) }
      [IO.File]::Move($rlog, $l1)
      Write-MLog 'rclone-log-rolled'
    }
  } catch { }
}

function Log-RcloneTail([int]$n) {
  try {
    if ([IO.File]::Exists($rlog)) {
      foreach ($ln in @(Get-Content $rlog -Tail $n -ErrorAction SilentlyContinue)) {
        Write-MLog ('rclone-log ' + (Esc-Text $ln))
      }
    }
  } catch { }
}

# ---- single instance (contract 1): loser exits silently, no log ----
$mutex = New-Object System.Threading.Mutex($false, 'Global\EcsMountGuard')
$owned = $false
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { exit 0 }

try {
  if (-not [IO.Directory]::Exists($base)) { [void][IO.Directory]::CreateDirectory($base) }
  if (-not [IO.Directory]::Exists($cacheDir)) { [void][IO.Directory]::CreateDirectory($cacheDir) }
  [IO.File]::WriteAllText((Join-Path $base 'ecsmount.lock'), '')
} catch { }
Write-MLog ('guardian-start pid=' + $PID + ' mp=' + (Esc-Text $mp))

# ---- fail-closed precheck (contract 2) ----
$preOk = $true
if (-not [IO.File]::Exists($rcloneExe)) { Write-MLog 'PRECHK-FAIL rclone-exe-absent'; $preOk = $false }
else {
  $rs = Sha16 $rcloneExe
  Write-MLog ('precheck rclone bytes=' + ([IO.FileInfo]::new($rcloneExe)).Length + ' sha16=' + $rs)
  if ($rs -ne $rcloneSha) { Write-MLog 'PRECHK-FAIL rclone-sha16'; $preOk = $false }
}
$keyFile = ''
if (-not [IO.File]::Exists($conf)) { Write-MLog 'PRECHK-FAIL conf-absent'; $preOk = $false }
else {
  $sect = ''; $kv = @{}
  foreach ($ln in [IO.File]::ReadAllLines($conf)) {
    $t = $ln.Trim()
    if ($t.StartsWith('[') -and $t.EndsWith(']')) { $sect = $t.Substring(1, $t.Length - 2) }
    elseif ($t -match '^([A-Za-z0-9_\-]+)\s*=\s*(.*)$') { if ($sect -eq 'pc') { $kv[$Matches[1]] = $Matches[2].Trim() } }
  }
  $four = @('host', 'port', 'user', 'key_file')
  $miss = @($four | Where-Object { -not $kv.ContainsKey($_) -or $kv[$_] -eq '' })
  Write-MLog ('precheck conf bytes=' + ([IO.FileInfo]::new($conf)).Length + ' sha16=' + (Sha16 $conf) + ' fourKeysNonEmpty=' + ($miss.Count -eq 0))
  if ($miss.Count -gt 0) { Write-MLog ('PRECHK-FAIL conf-keys ' + ($miss -join ',')); $preOk = $false }
  else { $keyFile = $kv['key_file'] }
}
if ($keyFile -ne '') {
  if (-not [IO.File]::Exists($keyFile)) { Write-MLog 'PRECHK-FAIL keyfile-absent'; $preOk = $false }
  else { Write-MLog ('precheck keyfile bytes=' + ([IO.FileInfo]::new($keyFile)).Length) }
}
$drv = @(Get-CimInstance Win32_SystemDriver -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'WinFsp*' -and $_.State -eq 'Running' })
Write-MLog ('precheck winfsp-running=' + $drv.Count)
if ($drv.Count -lt 1) { Write-MLog 'PRECHK-FAIL winfsp-not-running'; $preOk = $false }
if (-not $preOk) { Write-MLog 'guard-exit reason=precheck'; try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1 }

# ---- rclone child management (contracts 4/5) ----
# stdio capture via Register-ObjectEvent + Get-Event queue: scriptblock
# delegates on add_*DataReceived run on threadpool threads with no runspace
# and silently never fire (verified on PC 2026-11-20, count=0). The event
# queue forwarder is thread-safe; the main loop drains it.
$script:stdioLogged = 0
$script:child = $null

function Quote-Arg([string]$a) {
  if ($a -match '[\s"]') { return '"' + ($a -replace '"', '\"') + '"' }
  return $a
}

function Deregister-ChildEvents([int]$cpid) {
  foreach ($sid in @(('ecsmount-out-' + $cpid), ('ecsmount-err-' + $cpid))) {
    try { Unregister-Event -SourceIdentifier $sid -ErrorAction SilentlyContinue } catch { }
  }
}

function Start-MountChild {
  Rotate-RcloneLog
  $script:stdioLogged = 0
  $argArr = @('mount', $remote, $mp, '--config', $conf, '--read-only',
    '--vfs-cache-mode', 'full', '--vfs-cache-max-size', '4G', '--cache-dir', $cacheDir,
    '--volname', 'PC_WebArch', '--dir-cache-time', '15s', '--sftp-idle-timeout', '60s',
    '--sftp-connections', '2', '--low-level-retries', '20', '--transfers', '2',
    '--checkers', '2', '--log-file', $rlog, '--log-level', 'NOTICE')
  $argLine = (($argArr | ForEach-Object { Quote-Arg $_ }) -join ' ')
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $rcloneExe
  $psi.Arguments = $argLine
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.WorkingDirectory = $base
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $p = [System.Diagnostics.Process]::Start($psi)
  Register-ObjectEvent -InputObject $p -EventName OutputDataReceived -SourceIdentifier ('ecsmount-out-' + $p.Id) | Out-Null
  Register-ObjectEvent -InputObject $p -EventName ErrorDataReceived -SourceIdentifier ('ecsmount-err-' + $p.Id) | Out-Null
  $p.BeginOutputReadLine(); $p.BeginErrorReadLine()
  Write-MLog ('mount-start pid=' + $p.Id)
  return $p
}

function Drain-ChildOutput([int]$max) {
  # Drain queued stdio events (first-screen capture, cap 300 lines per child;
  # always Remove-Event so the queue cannot grow unbounded).
  $n = 0
  foreach ($ev in @(Get-Event | Where-Object { $_.SourceIdentifier -like 'ecsmount-*' })) {
    $d = $null
    try { $d = $ev.SourceEventArgs.Data } catch { }
    if ($null -ne $d -and $script:stdioLogged -lt 300) {
      Write-MLog ('rclone-stdio ' + (Esc-Text $d)); $script:stdioLogged++
    }
    Remove-Event -EventIdentifier $ev.EventIdentifier -ErrorAction SilentlyContinue
    $n++
    if ($n -ge $max) { break }
  }
}

function Wait-Ready($p) {
  for ($i = 0; $i -lt 45; $i++) {
    Start-Sleep -Seconds 2
    Drain-ChildOutput 20
    if ($p.HasExited) {
      Write-MLog ('mount-exit code=' + $p.ExitCode)
      Log-RcloneTail 15
      return $false
    }
    if ((Probe-Dir $mp).StartsWith('REPARSE')) { return $true }
  }
  Write-MLog 'MOUNT-TIMEOUT'
  Log-RcloneTail 15
  Stop-Child $p
  return $false
}

function Invoke-SelfCheck {
  $f = Join-Path $mp 'zhuxiang-jiu\deploy\trae_agent\ta_config.json'
  for ($try = 1; $try -le 3; $try++) {
    try {
      $fi = [IO.FileInfo]::new($f)
      $bytes = $fi.Length
      $mt = $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')
      $fs = [IO.File]::Open($f, 'Open', 'Read', 'ReadWrite')
      $bb = [byte[]]::new(16); [void]$fs.Read($bb, 0, 16)
      $hex = -join ($bb | ForEach-Object { $_.ToString('x2') })
      $fs.Close()
      $sha = Sha16 $f
      $pe = @([IO.Directory]::GetFileSystemEntries([IO.Path]::GetDirectoryName($f))).Count
      $rootAll = @([IO.Directory]::GetFileSystemEntries($mp))
      $rn = @($rootAll | ForEach-Object { [IO.Path]::GetFileName($_) } | Sort-Object)
      $sig = Get-NameSig $rn
      $vis = @(Get-ChildItem -LiteralPath $mp -ErrorAction Stop).Count
      $ok = ($bytes -eq $expBytes) -and ($mt -eq $expMtime) -and ($hex -eq $expHex) -and ($sha -eq $expSha) -and ($pe -eq $expParent) -and ($rootAll.Count -eq $expRootAll) -and ($sig -eq $expRootSig)
      Write-MLog ('SELFCHECK ok=' + $ok + ' bytes=' + $bytes + ' mtime=' + $mt + ' first16hex=' + $hex + ' sha16=' + $sha + ' parentEntries=' + $pe + ' rootEntries-all=' + $rootAll.Count + ' rootEntries-visible=' + $vis + ' rootNameSig=' + $sig)
      return $ok
    } catch {
      Write-MLog ('selfcheck-retry try=' + $try + ' err=' + (Esc-Text $_.Exception.Message))
      Start-Sleep -Seconds 5
    }
  }
  Write-MLog 'SELFCHECK-FAIL unreadable'
  return $false
}

function Find-MountOwner {
  $procs = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue)
  foreach ($p in $procs) {
    $cl = [string]$p.CommandLine
    if ($cl -like '*mount*' -and $cl -like ('*' + $remote + '*') -and $cl -like '*PC_WebArch*') { return $p }
  }
  return $null
}

function Stop-Child($p) {
  if ($null -eq $p) { return }
  try { if (-not $p.HasExited) { $p.Kill(); [void]$p.WaitForExit(10000) } } catch { }
  Drain-ChildOutput 200
  Deregister-ChildEvents ([int]$p.Id)
}

# ---- mount point branch (contract 3) ----
$adopted = $null
$st = Probe-Dir $mp
Write-MLog ('mp-state ' + $st)
if ($st.StartsWith('REPARSE')) {
  $own = Find-MountOwner
  if ($null -ne $own) {
    $adopted = $own
    Write-MLog ('adopt-existing pid=' + $own.ProcessId)
  } else {
    # stale reparse without owner: wait up to 60s (WinFsp delayed unmount, D15)
    $resolved = $false
    for ($i = 0; $i -lt 30; $i++) {
      Start-Sleep -Seconds 2
      $st = Probe-Dir $mp
      if (-not $st.StartsWith('REPARSE')) { $resolved = $true; break }
      $own = Find-MountOwner
      if ($null -ne $own) { $adopted = $own; Write-MLog ('adopt-existing pid=' + $own.ProcessId); $resolved = $true; break }
    }
    if (-not $resolved) { Write-MLog 'guard-exit reason=stale-reparse'; try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1 }
  }
}
if ($null -eq $adopted) {
  $st = Probe-Dir $mp
  # D33: rclone+WinFsp requires the mountpoint ABSENT (it creates the reparse
  # point itself). Never create the dir; remove an empty PLAIN dir before mount.
  if ($st.StartsWith('PLAIN')) {
    $entries = @([IO.Directory]::GetFileSystemEntries($mp))
    if ($entries.Count -gt 0) {
      foreach ($e in $entries) {
        $en = Esc-Text ([IO.Path]::GetFileName($e))
        if ([IO.Directory]::Exists($e)) {
          $sub = @([IO.Directory]::GetFileSystemEntries($e)).Count
          Write-MLog ('BLOCKER kind=DIR name=' + $en + ' sub=' + $sub)
        } else {
          Write-MLog ('BLOCKER kind=FILE name=' + $en + ' bytes=' + ([IO.FileInfo]::new($e)).Length)
        }
      }
      Write-MLog 'guard-exit reason=blocker'
      try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1
    }
    [IO.Directory]::Delete($mp)
    Write-MLog 'mp-empty-removed'
  }
  $script:child = Start-MountChild
  if (-not (Wait-Ready $script:child)) { Write-MLog 'guard-exit reason=mount-failed'; try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1 }
}
if (-not (Invoke-SelfCheck)) {
  Write-MLog 'SELFCHECK-FAIL'
  Stop-Child $script:child
  Write-MLog 'guard-exit reason=selfcheck'
  try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1
}
$mountPid = 0
if ($null -ne $script:child) { $mountPid = $script:child.Id } elseif ($null -ne $adopted) { $mountPid = [int]$adopted.ProcessId }
Write-MLog ('mount-ready pid=' + $mountPid)

# ---- resident health loop (contract 7) ----
$backoff = 10
$fails = 0
$round = 0
while ($true) {
  Start-Sleep -Seconds 30
  $round++
  Drain-ChildOutput 100
  $alive = $false
  if ($null -ne $script:child) { $alive = (-not $script:child.HasExited) }
  elseif ($null -ne $adopted) {
    # pid-reuse safe: owner must still be the same pid with the mount cmdline
    $own = Find-MountOwner
    if ($null -ne $own) { $alive = ([int]$own.ProcessId -eq [int]$adopted.ProcessId) }
  }
  $reparse = (Probe-Dir $mp).StartsWith('REPARSE')
  if ($alive -and $reparse) {
    if ($fails -gt 0) { Write-MLog ('mount-recovered pid=' + $mountPid) }
    $fails = 0; $backoff = 10
    if (($round % 10) -eq 0) { Write-MLog ('health-ok pid=' + $mountPid + ' round=' + $round) }
    continue
  }
  $fails++
  Write-MLog ('mount-unhealthy alive=' + $alive + ' reparse=' + $reparse + ' fails=' + $fails)
  Stop-Child $script:child
  $script:child = $null; $adopted = $null
  # wait for WinFsp delayed unmount (D15): up to 60s
  for ($i = 0; $i -lt 30; $i++) {
    if (-not (Probe-Dir $mp).StartsWith('REPARSE')) { break }
    Start-Sleep -Seconds 2
  }
  $st = Probe-Dir $mp
  if ($st.StartsWith('REPARSE')) { Write-MLog 'stale-reparse-wait'; Start-Sleep -Seconds $backoff; if ($backoff -lt 300) { $backoff = $backoff * 2; if ($backoff -gt 300) { $backoff = 300 } }; continue }
  if ($st.StartsWith('PLAIN')) {
    $entries = @([IO.Directory]::GetFileSystemEntries($mp))
    if ($entries.Count -gt 0) {
      foreach ($e in $entries) {
        $en = Esc-Text ([IO.Path]::GetFileName($e))
        if ([IO.Directory]::Exists($e)) { Write-MLog ('BLOCKER kind=DIR name=' + $en + ' sub=' + @([IO.Directory]::GetFileSystemEntries($e)).Count) }
        else { Write-MLog ('BLOCKER kind=FILE name=' + $en + ' bytes=' + ([IO.FileInfo]::new($e)).Length) }
      }
      Write-MLog 'guard-exit reason=blocker'
      try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose(); exit 1
    }
    [IO.Directory]::Delete($mp)
    Write-MLog 'mp-empty-removed'
  }
  # D33: ABSENT stays ABSENT; WinFsp creates the mountpoint itself.
  $jitter = Get-Random -Minimum 0 -Maximum 6
  Write-MLog ('remount-backoff sleep=' + ($backoff + $jitter) + 's')
  Start-Sleep -Seconds ($backoff + $jitter)
  if ($backoff -lt 300) { $backoff = $backoff * 2; if ($backoff -gt 300) { $backoff = 300 } }
  $script:child = Start-MountChild
  if ((Wait-Ready $script:child) -and (Invoke-SelfCheck)) {
    $mountPid = $script:child.Id
    Write-MLog ('mount-ready pid=' + $mountPid)
  } else {
    Stop-Child $script:child
    $script:child = $null
  }
}