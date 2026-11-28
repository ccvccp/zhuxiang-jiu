# zombie-sweep.ps1 - attributed successor of legacy C:\mnt\zombie_sweep.ps1
# (D21 ruling: build attributed takeover first, verify, then stop legacy and
# archive-delete the four legacy files). Runs as SYSTEM via \EcsSweep
# (BootTrigger, PT0S, IgnoreNew, RestartOnFailure 999 x PT1M), mirroring the
# \EcsMount task shape. Sweep semantics IDENTICAL to legacy sha16
# 16a26ec2ab402a37: every 600s kill sshd.exe zombies whose CommandLine ends
# with -R/-z, age > 5 min, zero TCP connections. NEVER kill port-2222 Listen
# owners (the reverse-tunnel sshd -z; an idle forward has zero connections
# and killing it drops the PC tunnel). Never touches rclone.
# Conventions mirror ecsmount.ps1: Global mutex single instance (loser exits
# 0 silently, no log), 0-byte lock marker, log rolling 4MB x 3, ASCII only,
# no IEX, no hardcoded secrets. Each round logs one heartbeat line so the
# takeover gate can observe liveness (legacy only logged when killed > 0).
$ErrorActionPreference = 'Continue'
$base = 'C:\ProgramData\ecsmount'
$log  = Join-Path $base 'zombie_sweep.log'
$mutex = New-Object System.Threading.Mutex($false, 'Global\EcsSweepGuard')
$owned = $false
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { exit 0 }

function WLog([string]$m) {
  try {
    if (-not [IO.Directory]::Exists($base)) { [void][IO.Directory]::CreateDirectory($base) }
    if ([IO.File]::Exists($log) -and ([IO.FileInfo]::new($log)).Length -gt 4194304) {
      $l1 = "$log.1"; $l2 = "$log.2"
      if ([IO.File]::Exists($l2)) { [IO.File]::Delete($l2) }
      if ([IO.File]::Exists($l1)) { [IO.File]::Move($l1, $l2) }
      [IO.File]::Move($log, $l1)
    }
    [IO.File]::AppendAllText($log, ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m + "`r`n"), [Text.Encoding]::ASCII)
  } catch { }
}

try {
  if (-not [IO.Directory]::Exists($base)) { [void][IO.Directory]::CreateDirectory($base) }
  [IO.File]::WriteAllText((Join-Path $base 'zombie_sweep.lock'), '')
} catch { }
WLog ('sweeper-start pid=' + $PID)
while ($true) {
  $killed = 0
  $cand = 0
  # Never sweep the process owning the reverse-tunnel listener on 2222.
  $tunnelPids = @{}
  foreach ($l in @(Get-NetTCPConnection -State Listen -LocalPort 2222 -ErrorAction SilentlyContinue)) {
    if ($l.OwningProcess) { $tunnelPids[[int]$l.OwningProcess] = $true }
  }
  foreach ($sp in @(Get-CimInstance Win32_Process -Filter "Name='sshd.exe'" -ErrorAction SilentlyContinue | Where-Object { [string]$_.CommandLine -match '\s-[Rz]\s*$' })) {
    if ($tunnelPids.ContainsKey([int]$sp.ProcessId)) { continue }
    $cand++
    if ($sp.CreationDate -lt (Get-Date).AddMinutes(-5)) {
      $c = @(Get-NetTCPConnection -OwningProcess $sp.ProcessId -ErrorAction SilentlyContinue)
      if ($c.Count -eq 0) {
        Stop-Process -Id $sp.ProcessId -Force -ErrorAction SilentlyContinue
        $killed++
      }
    }
  }
  WLog ('sweep-round killed=' + $killed + ' candidates=' + $cand + ' protected=' + (($tunnelPids.Keys | Sort-Object) -join ','))
  Start-Sleep -Seconds 600
}