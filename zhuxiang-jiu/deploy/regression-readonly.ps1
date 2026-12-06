# regression-readonly.ps1 - daily READ-ONLY regression patrol, 3 boxes.
# Gap-2 deliverable (report 20261121 sec.5). Authority: design
# zhuxiang-jiu/deploy/ecsmount-redesign-20261119.md sec.6 (G1..G5) + sec.6.6.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File this.ps1 -Box old|new|box3
# Exit: 0=PASS 1=FAIL 2=NEEDS-EVIDENCE (fail-closed, design 6.6).
# READ-ONLY: no mount writes, no rclone calls, no task changes, never touches
# EcsMount/EcsSweep/TunnelWatchdog. Only local writes: own log/receipt/baseline
# under C:\ProgramData\ecsmount\regression. ASCII only; CJK path via [char].
# Baseline-agnostic: expected G1/G2 values are parsed AT RUNTIME from the
# deployed C:\ProgramData\ecsmount\ecsmount.ps1 ($exp* constants, design 6.0
# sole-truth chain). Parse failure => FAIL. Follows future baseline moves.
# Registered adaptations vs design sec.6 (daily patrol, honest, fail-closed):
#  A1 G3: no write probes (6.3 a/b/c). Verify owner cmdline has --read-only
#     and owner count==1. Full 3-part proof stays with PC-side P4.
#  A2 G4: guard-exit / mount-exit255 counted since latest guardian-start,
#     and rclone.log ERROR lines counted only from latest mount-start
#     (current session) -- rclone.log is append-only across sessions and
#     only rotates >4MB while rclone is stopped, so whole-log counts were
#     permanently polluted by the 2026-11-21 incident (198 stale lines).
#  A3 G4 D35 (box3): condition 4 needs PC ecstunnel.log which is not
#     readable from the box => structural checks only; candidate clusters
#     => NEEDS-EVIDENCE (exit 2), never auto-exempt.
#  A4 G5: TASKROOT regression = local XML-sha16 fingerprint baseline diff
#     (first run initializes, exit 2). D13 face (design 6.5): config DIFF
#     with State unchanged => NEEDS-EVIDENCE; State changed / Disabled =>
#     FAIL. No cross-box exemption reuse.
#  A5 G5 dependency/business faces (6.5 items 2/3) are NOT re-run daily;
#     static DEP checks only (as s05-tpl-p4.ps1).
#  A6 G4 loopback gate is a LEAK detector, not an idle metric: peak cap
#     <=8. Evidence 2026-11-21: mount rclone (pid 28928) holds 2 pooled
#     SFTP channels and a concurrent forensic rclone (--sftp-concurrency 2)
#     holds 2 more => steady 4 is legitimate multiplexing. Steady <=1 was
#     only the P4 idle-acceptance metric. Owning pids logged for attribution.
#  A7 G1/G2 baseline-value drift (rootAll/nameSig/five-dim mismatch while
#     structure is intact and anchor readable) => NEEDS-EVIDENCE (exit 2,
#     still NOT pass per 6.6): live dev drifts the root name set; exact
#     match remains the P4 acceptance gate. Structural break / unreadable
#     anchor => hard FAIL.
param(
  [Parameter(Mandatory = $true)][ValidateSet('old', 'new', 'box3')][string]$Box
)
$ErrorActionPreference = 'Continue'
$base = 'C:\ProgramData\ecsmount'
$rdir = Join-Path $base 'regression'
$cn = -join [char[]](0x7F51, 0x7AD9, 0x67B6, 0x6784, 0x8BBE, 0x8BA1)
$mp = 'C:\' + $cn
$remote = 'pc:/D:/' + $cn
$mlog = Join-Path $base 'ecsmount.log'
$rlog = Join-Path $base 'rclone.log'
$plog = Join-Path $rdir 'regression.log'
$receipt = Join-Path $rdir ('regression-last-' + $Box + '.txt')
$baseFile = Join-Path $rdir ('taskroot-baseline-' + $Box + '.txt')
$port = 2222
if ($Box -eq 'new') { $port = 2223 }
if ($Box -eq 'box3') { $port = 2224 }
$lines = New-Object System.Collections.Generic.List[string]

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
function Sha16-Text([string]$s) {
  $sh = [Security.Cryptography.SHA256]::Create()
  $h = $sh.ComputeHash([Text.Encoding]::UTF8.GetBytes($s))
  return ((-join ($h | ForEach-Object { $_.ToString('x2') })).Substring(0, 16))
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
function L([string]$s) {
  $lines.Add($s)
  try {
    if (-not [IO.Directory]::Exists($rdir)) { [void][IO.Directory]::CreateDirectory($rdir) }
    if ([IO.File]::Exists($plog) -and ([IO.FileInfo]::new($plog)).Length -gt 4194304) {
      $l1 = "$plog.1"; $l2 = "$plog.2"
      if ([IO.File]::Exists($l2)) { [IO.File]::Delete($l2) }
      if ([IO.File]::Exists($l1)) { [IO.File]::Move($l1, $l2) }
      [IO.File]::Move($plog, $l1)
    }
    [IO.File]::AppendAllText($plog, ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $s + "`r`n"), [Text.Encoding]::ASCII)
  } catch { }
}
function Finish([int]$code) {
  try { [IO.File]::WriteAllText($receipt, (($lines -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII) } catch { }
  $txt = ($lines -join "`r`n") + "`r`n"
  $bytes = [Text.Encoding]::ASCII.GetBytes($txt)
  if ($bytes.Length -gt 18432) {
    $txt = "[TRUNCATED head, keep tail <=18432B per design 6.6]`r`n" + [Text.Encoding]::ASCII.GetString($bytes, $bytes.Length - 18000, 18000)
  }
  Write-Host $txt
  exit $code
}
trap { L ('TRAP ' + (Esc-Text $_.Exception.Message)); Finish 1 }
# single instance: loser exits silently (same pattern as ecsmount.ps1)
$created = $false
$mtx = New-Object System.Threading.Mutex($true, 'Global\EcsRegressionReadonly', [ref]$created)
if (-not $created) { exit 0 }

L ('regression-start box=' + $Box + ' pid=' + $PID + ' port=' + $port)

# ---------- baseline parse (fail-closed) ----------
$dep = Join-Path $base 'ecsmount.ps1'
if (-not [IO.File]::Exists($dep)) { L 'BASELINE deployed script ABSENT'; L 'VERDICT FAIL'; Finish 1 }
$depText = [IO.File]::ReadAllText($dep)
$expBytes = -1; $expParent = -1; $expRootAll = -1; $expRootSig = -1
$expMtime = ''; $expHex = ''; $expSha = ''
$m = [regex]::Match($depText, '\$expBytes\s*=\s*(\d+)'); if ($m.Success) { $expBytes = [int]$m.Groups[1].Value }
$m = [regex]::Match($depText, "\`$expMtime\s*=\s*'([^']+)'"); if ($m.Success) { $expMtime = $m.Groups[1].Value }
$m = [regex]::Match($depText, "\`$expHex\s*=\s*'([^']+)'"); if ($m.Success) { $expHex = $m.Groups[1].Value }
$m = [regex]::Match($depText, "\`$expSha\s*=\s*'([^']+)'"); if ($m.Success) { $expSha = $m.Groups[1].Value }
$m = [regex]::Match($depText, '\$expParent\s*=\s*(\d+)'); if ($m.Success) { $expParent = [int]$m.Groups[1].Value }
$m = [regex]::Match($depText, '\$expRootAll\s*=\s*(\d+)'); if ($m.Success) { $expRootAll = [int]$m.Groups[1].Value }
$m = [regex]::Match($depText, '\$expRootSig\s*=\s*(\d+)'); if ($m.Success) { $expRootSig = [int]$m.Groups[1].Value }
$anchorRel = ''
$m = [regex]::Match($depText, "\`$f\s*=\s*Join-Path \`$mp '([^']+)'"); if ($m.Success) { $anchorRel = $m.Groups[1].Value }
$parseOk = (($expBytes -ge 0) -and ($expMtime -ne '') -and ($expHex -ne '') -and ($expSha -ne '') -and ($expParent -ge 0) -and ($expRootAll -ge 0) -and ($expRootSig -ge 0) -and ($anchorRel -ne ''))
L ('BASELINE parsed=' + $parseOk + ' depSha16=' + (Sha16 $dep) + ' expBytes=' + $expBytes + ' expSha=' + $expSha + ' expParent=' + $expParent + ' rootAll=' + $expRootAll + ' rootSig=' + $expRootSig + ' anchor=' + (Esc-Text $anchorRel))
if (-not $parseOk) { L 'VERDICT FAIL (baseline parse, fail-closed)'; Finish 1 }

# ---------- G1 structure (contract-exact: Invoke-SelfCheck L260-262) ----------
$g1struct = $false; $g1drift = $false
try {
  $di = [IO.DirectoryInfo]::new($mp)
  $reparseOk = [IO.Directory]::Exists($mp) -and (($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
  $all = @([IO.Directory]::GetFileSystemEntries($mp))
  $rn = @($all | ForEach-Object { [IO.Path]::GetFileName($_) } | Sort-Object)
  $vis = @(Get-ChildItem -LiteralPath $mp -ErrorAction Stop).Count
  $sig = Get-NameSig $rn
  $g1struct = $reparseOk
  $g1drift = (($all.Count -ne $expRootAll) -or ($sig -ne $expRootSig))
  L ('G1 ' + (Probe-Dir $mp) + ' reparseAttr=' + $reparseOk + ' rootAll=' + $all.Count + ' rootVisible=' + $vis + ' nameSig=' + $sig + ' struct=' + $g1struct + ' drift=' + $g1drift)
} catch { L ('G1 FAIL ex=' + (Esc-Text $_.Exception.Message)) }
$g1 = ($g1struct -and -not $g1drift)

# ---------- G2 five-dimension read (anchor path parsed from deployed script) ----------
$g2read = $false; $g2drift = $false
$cfg = Join-Path $mp $anchorRel
try {
  $fi = [IO.FileInfo]::new($cfg)
  $fs = [IO.File]::Open($cfg, 'Open', 'Read', 'ReadWrite')
  $buf = New-Object byte[] 16
  $n = $fs.Read($buf, 0, 16); $fs.Close()
  $hex = -join ($buf[0..($n - 1)] | ForEach-Object { $_.ToString('x2') })
  $mt = $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')
  $sha = Sha16 $cfg
  $par = @([IO.Directory]::GetFileSystemEntries([IO.Path]::GetDirectoryName($cfg))).Count
  $g2read = $true
  $g2drift = (($fi.Length -ne $expBytes) -or ($mt -ne $expMtime) -or ($hex -ne $expHex) -or ($sha -ne $expSha) -or ($par -ne $expParent))
  L ('G2 bytes=' + $fi.Length + ' mtime=' + $mt + ' first16hex=' + $hex + ' sha16=' + $sha + ' parent=' + $par + ' read=True drift=' + $g2drift)
} catch { L ('G2 FAIL ex=' + (Esc-Text $_.Exception.Message)) }
$g2 = ($g2read -and -not $g2drift)

# ---------- G3 read-only proof (adaptation A1) ----------
$owners = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue | Where-Object {
    ($_.CommandLine -like '*mount*') -and ($_.CommandLine -like ('*' + $remote + '*')) -and ($_.CommandLine -like '*PC_WebArch*')
  })
$roOk = $false
if ($owners.Count -eq 1) { $roOk = ($owners[0].CommandLine -like '*--read-only*') }
L ('G3 ownerCount=' + $owners.Count + ' roFlag=' + $roOk + ' (A1: no write probe in daily patrol) => ' + $(if ($roOk) { 'PASS' } else { 'FAIL' }))
# ---------- G4 tunnel steady state ----------
function Read-SharedLines([string]$p) {
  try {
    $fs = [IO.File]::Open($p, 'Open', 'Read', 'ReadWrite')
    $sr = New-Object IO.StreamReader($fs, [Text.Encoding]::UTF8)
    $t = $sr.ReadToEnd(); $sr.Close()
    return @($t -split "`r?`n")
  } catch { return $null }
}
function Parse-Ts([string]$line) {
  $mm = [regex]::Match($line, '^(\d{4}[-/]\d{2}[-/]\d{2} \d{2}:\d{2}:\d{2})')
  if (-not $mm.Success) { return $null }
  try { return [datetime]::ParseExact($mm.Groups[1].Value.Replace('/', '-'), 'yyyy-MM-dd HH:mm:ss', $null) } catch { return $null }
}
$bannerOkCount = 0
for ($i = 1; $i -le 3; $i++) {
  $ok = $false
  try {
    $tc = New-Object Net.Sockets.TcpClient
    $iar = $tc.BeginConnect('127.0.0.1', $port, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(5000) -and $tc.Connected) {
      $tc.EndConnect($iar)
      $st = $tc.GetStream(); $st.ReadTimeout = 5000
      $b = New-Object byte[] 128
      $nn = $st.Read($b, 0, 128)
      $banner = [Text.Encoding]::ASCII.GetString($b, 0, $nn).Trim()
      $ok = ($banner -like 'SSH-2.0-OpenSSH_for_Windows_9.8*')
      L ('G4 banner#' + $i + ' ' + (Esc-Text $banner) + ' ok=' + $ok)
    } else { L ('G4 banner#' + $i + ' CONNECT-TIMEOUT') }
    $tc.Close()
  } catch { L ('G4 banner#' + $i + ' ex=' + (Esc-Text $_.Exception.Message)) }
  if ($ok) { $bannerOkCount++ }
  if ($i -lt 3) { Start-Sleep -Seconds 2 }
}
$bannerOk = ($bannerOkCount -eq 3)
$lb = -1; $lbPids = ''
try {
  $lbc = @(Get-NetTCPConnection -LocalPort $port -State Established -ErrorAction Stop | Where-Object { ($_.RemoteAddress -eq '127.0.0.1') -or ($_.RemoteAddress -eq '::1') })
  $lb = $lbc.Count
  $lbPids = (@($lbc | ForEach-Object { [string]$_.OwningProcess } | Sort-Object -Unique) -join ',')
} catch { $lb = -2 }
$lbOk = (($lb -ge 0) -and ($lb -le 8))
L ('G4 loopback=' + $lb + ' pids=' + $lbPids + ' peakLimit=8 (A6 leak-detector) ok=' + $lbOk)
# ecsmount.log session counts (A2: since latest guardian-start)
$ml = Read-SharedLines $mlog
$guardExit = -1; $mountExit = -1; $lastMountStart = $null; $mountStartCount = 0; $lastHealthOk = $null
if ($null -eq $ml) { L 'G4 ecsmount.log UNREADABLE (fail-closed)' } else {
  $anchor = -1
  for ($i = 0; $i -lt $ml.Count; $i++) { if ($ml[$i] -match 'guardian-start') { $anchor = $i } }
  $from = 0
  if ($anchor -ge 0) { $from = $anchor } else { L 'G4 no guardian-start anchor, count whole log' }
  $guardExit = 0; $mountExit = 0
  for ($i = $from; $i -lt $ml.Count; $i++) {
    if ($ml[$i] -match 'guard-exit') { $guardExit++ }
    if ($ml[$i] -match 'mount-exit255') { $mountExit++ }
  }
  foreach ($ln in $ml) {
    if ($ln -match 'mount-start') { $mountStartCount++; $lastMountStart = Parse-Ts $ln }
    if ($ln -match 'health-ok') { $t = Parse-Ts $ln; if ($null -ne $t) { $lastHealthOk = $t } }
  }
}
$g4LogOk = (($guardExit -eq 0) -and ($mountExit -eq 0))
L ('G4 guard-exit=' + $guardExit + ' mount-exit255=' + $mountExit + ' (since guardian-start, A2) ok=' + $g4LogOk)
# rclone.log ERROR gate with D34 / D35 (design 6.4, 7.1)
$rl = Read-SharedLines $rlog
$errOk = $false; $d35Pending = $false
if ($null -eq $rl) { L 'G4 rclone.log UNREADABLE (fail-closed)' } else {
  # A2 consistency: scope ERROR counting to the CURRENT mount session
  # (>= latest mount-start). Unparseable lines are kept (fail-closed).
  $errsAll = @($rl | Where-Object { $_ -match ' ERROR : ' })
  $errs = $errsAll
  if ($null -ne $lastMountStart) {
    $errs = @($errsAll | Where-Object { $et = Parse-Ts $_; ($null -eq $et) -or ($et -ge $lastMountStart) })
  }
  $d34re = 'ERROR : symlinks not supported without the --links flag: /$'
  $d34Ok = $false
  if (($errs.Count -eq 1) -and ($errs[0] -match $d34re) -and ($null -ne $lastMountStart)) {
    $et = Parse-Ts $errs[0]
    if ($null -ne $et) { $dt = ($et - $lastMountStart).TotalSeconds; $d34Ok = (($dt -ge 0) -and ($dt -le 60)) }
  }
  if ($errs.Count -eq 0) { $errOk = $true }
  elseif ($d34Ok) { $errOk = $true }
  elseif ($Box -eq 'box3') {
    # D35 structural conditions 1,2,3,5,6,7,8 (A3: cond.4 PC-side evidence
    # cannot be gathered from the box => NEEDS-EVIDENCE, never auto-exempt)
    $c1 = $false
    if (($errs.Count -ge 2) -and ($errs[0] -match $d34re) -and ($null -ne $lastMountStart)) {
      $et0 = Parse-Ts $errs[0]
      if ($null -ne $et0) { $dt0 = ($et0 - $lastMountStart).TotalSeconds; $c1 = (($dt0 -ge 0) -and ($dt0 -le 60)) }
    }
    $rest = @($errs | Select-Object -Skip 1)
    $c2 = ($rest.Count -gt 0)
    foreach ($e in $rest) { if ($e -notmatch 'connection lost') { $c2 = $false } }
    $c3 = $false; $lastErrTs = $null
    if ($c2) {
      $ts = @()
      foreach ($e in $rest) { $t = Parse-Ts $e; if ($null -eq $t) { $c2 = $false } else { $ts += $t } }
      if ($c2 -and ($ts.Count -gt 0)) {
        $c3 = $true; $clStart = $ts[0]; $clPrev = $ts[0]
        for ($i = 1; $i -lt $ts.Count; $i++) {
          if (($ts[$i] - $clPrev).TotalSeconds -gt 60) {
            if (($clPrev - $clStart).TotalSeconds -gt 60) { $c3 = $false }
            $clStart = $ts[$i]
          }
          $clPrev = $ts[$i]
        }
        if (($clPrev - $clStart).TotalSeconds -gt 60) { $c3 = $false }
        $lastErrTs = $ts[$ts.Count - 1]
      }
    }
    $msPid = -1
    foreach ($ln in $ml) { $mm2 = [regex]::Match($ln, 'mount-start pid=(\d+)'); if ($mm2.Success) { $msPid = [int]$mm2.Groups[1].Value } }
    $ownerPid = -1
    if ($owners.Count -eq 1) { $ownerPid = [int]$owners[0].ProcessId }
    $c5 = (($mountStartCount -eq 1) -and ($msPid -eq $ownerPid) -and ($ownerPid -gt 0))
    $c6 = (($null -ne $lastHealthOk) -and ($null -ne $lastErrTs) -and ($lastHealthOk -gt $lastErrTs))
    # c7 is STRUCTURAL only (A7): value drift (g1/g2) must not break D35,
    # else historical jitter errors escalate to hard FAIL instead of exit 2.
    $c7 = ($g1struct -and $g2read -and $bannerOk)
    $c8 = (($lb -ge 0) -and ($lb -le 2))
    $structOk = ($c1 -and $c2 -and $c3 -and $c5 -and $c6 -and $c7 -and $c8)
    L ('G4 D35 struct c1=' + $c1 + ' c2=' + $c2 + ' c3=' + $c3 + ' c5=' + $c5 + ' c6=' + $c6 + ' c7=' + $c7 + ' c8=' + $c8 + ' => ' + $structOk)
    if ($structOk) { $d35Pending = $true }
  }
  L ('G4 rcloneERROR=' + $errs.Count + ' (all=' + $errsAll.Count + ', window=since-mount-start) d34ExemptOk=' + $d34Ok + ' d35Pending=' + $d35Pending + ' errOk=' + $errOk)
}
$g4 = ($bannerOk -and $lbOk -and $g4LogOk -and $errOk)
L ('G4 => ' + $(if ($g4) { 'PASS' } elseif ($d35Pending) { 'NEEDS-EVIDENCE (D35 cond.4 PC log)' } else { 'FAIL' }))
# ---------- G5 static config (design 6.5, s05-tpl-p4 semantics) ----------
$t = Get-ScheduledTask -TaskName 'EcsMount' -ErrorAction SilentlyContinue
$g5em = $false
if ($t) {
  $ex = Export-ScheduledTask -TaskName 'EcsMount'
  $g5em = ([string]$t.State -eq 'Running' -and ($ex -match '<UserId>S-1-5-18</UserId>') -and (@('S-1-5-18', 'SYSTEM', 'NT AUTHORITY\SYSTEM') -contains [string]$t.Principal.UserId) -and [string]$t.Principal.LogonType -eq 'ServiceAccount' -and [string]$t.Principal.RunLevel -eq 'Highest' -and @($t.Triggers).Count -eq 1 -and $t.Triggers[0].CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' -and $ex -match '<BootTrigger' -and $ex -notmatch '<Repetition' -and [string]$t.Actions[0].Execute -eq 'powershell.exe' -and [string]$t.Actions[0].Arguments -eq '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\ProgramData\ecsmount\ecsmount.ps1' -and [string]$t.Settings.ExecutionTimeLimit -eq 'PT0S' -and [string]$t.Settings.MultipleInstances -eq 'IgnoreNew' -and [string]$t.Settings.RestartCount -eq '999' -and [string]$t.Settings.RestartInterval -eq 'PT1M' -and $t.Settings.StartWhenAvailable -eq $true)
  L ('G5 EcsMount ok=' + $g5em + ' state=' + $t.State)
} else { L 'G5 EcsMount ABSENT' }
$rp = Get-ScheduledTask -TaskName 'RclonePMount' -ErrorAction SilentlyContinue
L ('G5 RclonePMount ' + $(if ($rp) { 'PRESENT' } else { 'ABSENT' }))
$g5rp = ($null -eq $rp)
$twOk = $false
$tw = Get-ScheduledTask -TaskName 'TunnelWatchdog' -ErrorAction SilentlyContinue
if ($Box -eq 'old') {
  L ('G5 TW ' + $(if ($tw) { 'PRESENT (unexpected, D23)' } else { 'ABSENT (expected, D23)' }))
  $twOk = ($null -eq $tw)
} else {
  if ($tw) {
    $twa = [string]$tw.Actions[0].Execute + ' ' + [string]$tw.Actions[0].Arguments
    $twScript = [IO.File]::Exists('C:\ProgramData\ecsmount\tunnel_watchdog.ps1')
    $twRep = ''
    try { $twRep = [string]$tw.Triggers[0].Repetition.Interval } catch { }
    L ('G5 TW state=' + $tw.State + ' scriptExists=' + $twScript + ' repInt=' + $twRep + ' action=' + (Esc-Text $twa))
    $twOk = ([string]$tw.State -eq 'Running' -and $twa -like '*C:\ProgramData\ecsmount\tunnel_watchdog.ps1*' -and $twScript)
  } else { L 'G5 TW ABSENT (expected PRESENT)' }
}
$depOk = $false
$su = 'C:\ProgramData\Microsoft\Windows\Start Menu\Programs\StartUp'
if ($Box -eq 'old') {
  $psu = Get-ScheduledTask -TaskName 'PSubstUser' -ErrorAction SilentlyContinue
  $dsk = @(Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='D:'" -ErrorAction SilentlyContinue)
  $dOk = ($dsk.Count -eq 1 -and [string]$dsk[0].FileSystem -eq 'NTFS' -and [IO.Directory]::Exists('D:\'))
  L ('G5 DEP PSubstUser=' + $(if ($psu) { $psu.State } else { 'ABSENT' }) + ' D-volumeOk=' + $dOk + ' psubstPs1=' + [IO.File]::Exists('C:\mnt\psubst.ps1') + ' mntVbs=' + [IO.File]::Exists('C:\mnt\subst-p.vbs') + ' startupVbs=' + [IO.File]::Exists((Join-Path $su 'subst-p.vbs')))
  $depOk = ($null -ne $psu -and [string]$psu.State -eq 'Disabled' -and $dOk -and -not [IO.File]::Exists('C:\mnt\subst-p.vbs') -and -not [IO.File]::Exists((Join-Path $su 'subst-p.vbs')))
  $sw = Get-ScheduledTask -TaskName 'EcsSweep' -ErrorAction SilentlyContinue
  $swSha = Sha16 (Join-Path $base 'zombie_sweep.ps1')
  $swOk = ($null -ne $sw -and [string]$sw.State -eq 'Running' -and $swSha -eq 'e466d59faa84a9e2')
  L ('G5 EcsSweep ok=' + $swOk + ' state=' + $(if ($sw) { $sw.State } else { 'ABSENT' }) + ' sweepSha16=' + $swSha)
  $depOk = ($depOk -and $swOk)
} else {
  $sd = Get-ScheduledTask -TaskName 'SubstD' -ErrorAction SilentlyContinue
  $v1 = [IO.File]::Exists('C:\mnt\subst-d.vbs')
  $v2 = [IO.File]::Exists((Join-Path $su 'subst-d.vbs'))
  L ('G5 DEP SubstD=' + $(if ($sd) { 'PRESENT' } else { 'ABSENT' }) + ' mntVbs=' + $v1 + ' startupVbs=' + $v2)
  $depOk = ($null -eq $sd -and -not $v1 -and -not $v2)
}
$g5static = ($g5em -and $g5rp -and $twOk -and $depOk)
L ('G5 static => ' + $(if ($g5static) { 'PASS' } else { 'FAIL' }))
# ---------- G5 TASKROOT fingerprint regression (A4, design 6.5/6.6) ----------
$rootGate = 'FAIL'; $rootNeedEvidence = $false
try {
  $rootTasks = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Sort-Object TaskName)
  L ('TASKROOT count=' + $rootTasks.Count)
  $cur = @{}; $curState = @{}
  foreach ($rt in $rootTasks) {
    $xml = Export-ScheduledTask -TaskName $rt.TaskName -TaskPath '\'
    $cur[$rt.TaskName] = Sha16-Text $xml
    $curState[$rt.TaskName] = [string]$rt.State
  }
  if (-not [IO.File]::Exists($baseFile)) {
    $bl = foreach ($k in ($cur.Keys | Sort-Object)) { $k + "`t" + $curState[$k] + "`t" + $cur[$k] }
    [IO.File]::WriteAllText($baseFile, (($bl -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
    L ('TASKROOT baseline-INIT count=' + $cur.Count + ' (first run cannot verify regression, exit 2)')
    $rootGate = 'INIT'; $rootNeedEvidence = $true
  } else {
    $old = @{}; $oldState = @{}
    foreach ($ln in [IO.File]::ReadAllLines($baseFile)) {
      $pp = $ln -split "`t"
      if ($pp.Count -eq 3) { $old[$pp[0]] = $pp[2]; $oldState[$pp[0]] = $pp[1] }
    }
    $added = @($cur.Keys | Where-Object { -not $old.ContainsKey($_) })
    $removed = @($old.Keys | Where-Object { -not $cur.ContainsKey($_) })
    $changed = @($cur.Keys | Where-Object { $old.ContainsKey($_) -and $old[$_] -ne $cur[$_] })
    $rootGate = 'PASS'
    foreach ($nm in $added) { L ('TASKROOT ADDED ' + (Esc-Text $nm)); $rootGate = 'FAIL' }
    foreach ($nm in $removed) { L ('TASKROOT REMOVED ' + (Esc-Text $nm)); $rootGate = 'FAIL' }
    foreach ($nm in $changed) {
      # D13 known face (design 6.5): OneDrive* / MicrosoftEdgeUpdate* /
      # BaiduPinyinUpdate*. stateSame required; evidence duty stays with us
      # => NEEDS-EVIDENCE, never auto-exempt, no cross-box reuse.
      $d13 = (($nm -like 'OneDrive*') -or ($nm -like 'MicrosoftEdgeUpdate*') -or ($nm -like 'BaiduPinyinUpdate*'))
      $stateSame = ($oldState[$nm] -eq $curState[$nm])
      if ($d13 -and $stateSame) {
        L ('TASKROOT D13-DIFF ' + (Esc-Text $nm) + ' stateSame=True => NEEDS-EVIDENCE (s04-od-evidence)')
        $rootNeedEvidence = $true
        if ($rootGate -ne 'FAIL') { $rootGate = 'NEEDS-EVIDENCE' }
      } else {
        L ('TASKROOT CHANGED ' + (Esc-Text $nm) + ' stateSame=' + $stateSame + ' d13=' + $d13 + ' => FAIL')
        $rootGate = 'FAIL'
      }
    }
    L ('TASKROOT diff added=' + $added.Count + ' removed=' + $removed.Count + ' changed=' + $changed.Count + ' => ' + $rootGate)
  }
} catch { L ('TASKROOT FAIL ex=' + (Esc-Text $_.Exception.Message)); $rootGate = 'FAIL' }

# ---------- verdict ----------
$hardFail = ((-not $g1struct) -or (-not $g2read) -or (-not $roOk) -or ((-not $g4) -and (-not $d35Pending)) -or (-not $g5static) -or ($rootGate -eq 'FAIL'))
$needs = ((-not $hardFail) -and ($g1drift -or $g2drift -or $d35Pending -or $rootNeedEvidence))
$code = 1; $verdict = 'FAIL'
if (-not $hardFail -and -not $needs) { $code = 0; $verdict = 'PASS' }
elseif ($needs) { $code = 2; $verdict = 'NEEDS-EVIDENCE' }
L ('VERDICT ' + $verdict + ' box=' + $Box + ' g1=' + $g1 + ' g2=' + $g2 + ' g3=' + $roOk + ' g4=' + $g4 + ' g5static=' + $g5static + ' root=' + $rootGate + ' drift=' + ($g1drift -or $g2drift) + ' exit=' + $code)
Finish $code