# ecstunnel.ps1 - S5 PC-side single tunnel guardian (design 3.6 / 5.2).
# One process owns all three reverse tunnels; no per-minute task instances.
# Runs as SYSTEM via \EcsTunnelGuard (BootTrigger, no repetition interval).
# Targets per design L49-51 + S7 attribution evidence (s04-s7attrib-pc):
#   old  pcshare@39.107.43.149  -R 0.0.0.0:2222:127.0.0.1:22  key ecs39107_pcshare_ed25519
#   new  pcshare@8.141.4.200    -R 0.0.0.0:2223:127.0.0.1:22  key ecs8141_pcshare_ed25519
#   box3 pcshare@8.141.114.98   -R 0.0.0.0:2224:127.0.0.1:22  key ecs39107_pcshare_ed25519
# Health (60s): ssh child alive AND ESTABLISHED to <host>:22 AND no new
#   suspicious stderr words. Unhealthy => kill child; dial loop logs
#   'dial-exit code=<rc>' and redials with backoff 10s doubling to 300s
#   plus jitter (design 3.6). Log rolling 4MB x 3. ASCII only.

# Keys live in the SYSTEM profile .ssh dir (copied from the user .ssh by the
# P1 deploy payload with a restrictive ACL: SYSTEM + Administrators only).
# Reading the user-profile keys directly as SYSTEM fails OpenSSH's strict
# permission check ("UNPROTECTED PRIVATE KEY FILE", observed 2026-11-20).
$ErrorActionPreference = 'Continue'
$base   = 'C:\ProgramData\ecstunnel'
$log    = Join-Path $base 'ecstunnel.log'
$sshExe = 'C:\Program Files\OpenSSH\ssh.exe'
$keyDir = 'C:\Windows\system32\config\systemprofile\.ssh'

function Write-GLog([string]$msg) {
  try {
    if (-not (Test-Path $base)) { New-Item -ItemType Directory -Path $base -Force | Out-Null }
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 4194304) {
      $l1 = "$log.1"; $l2 = "$log.2"
      if (Test-Path $l2) { Remove-Item $l2 -Force }
      if (Test-Path $l1) { Move-Item $l1 $l2 -Force }
      Move-Item $log $l1 -Force
    }
    $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg
    Add-Content -Path $log -Value $line -Encoding ASCII
  } catch { }
}

$mutex = New-Object System.Threading.Mutex($false, 'Global\EcsTunnelGuard')
$owned = $false
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { Write-GLog 'guard-exit reason=another-instance'; exit 0 }

$tunnels = @(
  @{ Name='old';  Host='39.107.43.149'; Port=2222; Key=(Join-Path $keyDir 'ecs39107_pcshare_ed25519') },
  @{ Name='new';  Host='8.141.4.200';   Port=2223; Key=(Join-Path $keyDir 'ecs8141_pcshare_ed25519') },
  @{ Name='box3'; Host='8.141.114.98';  Port=2224; Key=(Join-Path $keyDir 'ecs39107_pcshare_ed25519') }
)

# One runspace per tunnel. cmd /c wrapper appends ssh stderr to a per-tunnel
# file so the guardian can scan it; ssh.exe itself keeps a clean command line
# for identification. Exit code propagates through cmd.
$dialBlock = {
  param($t, $base, $sshExe)
  $errLog = Join-Path $base ('stderr-' + $t.Name + '.log')
  $backoff = 10
  while ($true) {
    $spec = '-R 0.0.0.0:' + $t.Port + ':127.0.0.1:22'
    $argline = '"' + $sshExe + '" -N ' + $spec + ' -i "' + $t.Key + '"' +
      ' -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3' +
      ' -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o TCPKeepAlive=yes -o LogLevel=ERROR' +
      ' pcshare@' + $t.Host + ' 2>> "' + $errLog + '"'
    $rc = -1
    try {
      $psi = New-Object System.Diagnostics.ProcessStartInfo
      $psi.FileName = 'C:\Windows\System32\cmd.exe'
      $psi.Arguments = '/c "' + $argline + '"'
      $psi.UseShellExecute = $false
      $psi.CreateNoWindow = $true
      $proc = [System.Diagnostics.Process]::Start($psi)
      $proc.WaitForExit()
      $rc = $proc.ExitCode
      $proc.Dispose()
    } catch { $rc = -1 }
    try {
      $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' dial-exit name=' + $t.Name + ' code=' + $rc + ' next-backoff=' + $backoff + 's'
      Add-Content -Path (Join-Path $base 'ecstunnel.log') -Value $line -Encoding ASCII
    } catch { }
    $jitter = Get-Random -Minimum 0 -Maximum 6
    Start-Sleep -Seconds ($backoff + $jitter)
    if ($backoff -lt 300) { $backoff = $backoff * 2; if ($backoff -gt 300) { $backoff = 300 } }
  }
}

function New-TunnelRunspace($t, $state) {
  # Seed the stderr scan offset with the CURRENT file length BEFORE the dial
  # starts: only output produced by this dial may be judged. Historical
  # content (e.g. a prior guardian's 'Permission denied') must never condemn
  # a fresh healthy tunnel (false kill observed 2026-11-20 21:39:47: first
  # 60s check scanned the whole history because ErrOffset started at 0).
  $eo = 0
  try {
    $el = Join-Path $base ('stderr-' + $t.Name + '.log')
    if (Test-Path $el) { $eo = (Get-Item $el).Length }
  } catch { $eo = 0 }
  $state.ErrOffset = $eo
  $ps = [PowerShell]::Create()
  [void]$ps.AddScript($dialBlock).AddArgument($t).AddArgument($base).AddArgument($sshExe)
  $state.Handle = $ps.BeginInvoke()
  $state.PS = $ps
  $state.Fails = 0
}

function Find-TunnelSsh($t) {
  $spec = '-R 0.0.0.0:' + $t.Port + ':127.0.0.1:22'
  $procs = @(Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" -ErrorAction SilentlyContinue)
  foreach ($p in $procs) {
    $cl = [string]$p.CommandLine
    if ($cl -like ('*' + $spec + '*') -and $cl -like ('*pcshare@' + $t.Host + '*')) { return [int]$p.ProcessId }
  }
  return 0
}

$states = @{}
foreach ($t in $tunnels) {
  $st = @{ PS=$null; Handle=$null; Fails=0; ErrOffset=0 }
  New-TunnelRunspace $t $st
  $states[$t.Name] = $st
}
Write-GLog ('guardian-start tunnels=' + $tunnels.Count + ' pid=' + $PID)

$exitReason = 'unknown'
try {
  while ($true) {
    Start-Sleep -Seconds 60
    foreach ($t in $tunnels) {
      $st = $states[$t.Name]
      $sshPid = Find-TunnelSsh $t
      $healthy = $false
      if ($sshPid -gt 0) {
        $estab = @(Get-NetTCPConnection -OwningProcess $sshPid -State Established -ErrorAction SilentlyContinue |
                   Where-Object { $_.RemoteAddress -eq $t.Host -and $_.RemotePort -eq 22 })
        $healthy = ($estab.Count -ge 1)
      }
      # scan new stderr bytes for suspicious words (design 3.6 word list)
      $errLog = Join-Path $base ('stderr-' + $t.Name + '.log')
      try {
        if (Test-Path $errLog) {
          $fi = Get-Item $errLog
          if ($fi.Length -gt 1048576) {
            $tail = @(Get-Content $errLog -Tail 200 -ErrorAction SilentlyContinue)
            Set-Content -Path $errLog -Value $tail -Encoding ASCII
            $fi = Get-Item $errLog
            $st.ErrOffset = $fi.Length
          }
          if ($fi.Length -gt $st.ErrOffset) {
            $fs = [IO.File]::Open($errLog, 'Open', 'Read', 'ReadWrite')
            [void]$fs.Seek($st.ErrOffset, 'Begin')
            $sr = New-Object IO.StreamReader($fs, [Text.Encoding]::ASCII)
            $new = $sr.ReadToEnd(); $sr.Close(); $fs.Close()
            $st.ErrOffset = $fi.Length
            if ($new -match 'forcibly closed|Connection reset|Connection closed by|code=255|Permission denied|Host key verification failed|kex_exchange') {
              $healthy = $false
              Write-GLog ('stderr-suspect name=' + $t.Name)
            }
          }
        }
      } catch { }
      if ($healthy) {
        if ($st.Fails -gt 0) { Write-GLog ('tunnel-recovered name=' + $t.Name) }
        $st.Fails = 0
      } else {
        $st.Fails++
        Write-GLog ('tunnel-unhealthy name=' + $t.Name + ' sshPid=' + $sshPid + ' fails=' + $st.Fails)
        if ($sshPid -gt 0) { try { Stop-Process -Id $sshPid -Force -ErrorAction Stop } catch { } }
        if ($st.Fails -ge 2) {
          Write-GLog ('redial-reset name=' + $t.Name)
          try { $st.PS.Stop(); $st.PS.Dispose() } catch { }
          New-TunnelRunspace $t $st
        }
      }
    }
  }
} catch {
  $exitReason = 'exception:' + $_.Exception.Message
} finally {
  Write-GLog ('guard-exit reason=' + $exitReason)
  foreach ($t in $tunnels) { try { $states[$t.Name].PS.Stop(); $states[$t.Name].PS.Dispose() } catch { } }
  try { $mutex.ReleaseMutex() } catch { }
  $mutex.Dispose()
}