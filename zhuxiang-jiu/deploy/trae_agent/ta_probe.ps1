# ta_probe.ps1 -- CloudGround Guardian five-layer probe (V3.5)
# Pure ASCII by design (PS 5.1 parses BOM-less UTF-8 as ANSI). Exit: 0 OK / 1 has FAIL / 2 ESCALATE.
# Observe-only services (auto_restart=false) are never restarted: postmaster uptime is audit gate evidence.
param(
  [string]$ConfigPath = "",
  [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot 'ta_config.json' }

$script:cfg = $null
$script:ledger = ''
$script:stateDir = ''
$script:statusList = New-Object System.Collections.ArrayList

function NowUtc { return (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') }

function LoadConfig([string]$p) {
  $raw = Get-Content -LiteralPath $p -Raw -Encoding UTF8
  return ($raw | ConvertFrom-Json)
}

# Dual-host config (V3.5): hosts.<COMPUTERNAME> overrides the top-level defaults, which stay at the
# OLD-box values so an unmigrated reader resolves exactly what it did before (zero behaviour change).
function GetHostCfg($cfg) {
  $h = $null
  try {
    $hn = [string]$env:COMPUTERNAME
    if ($hn -and ($null -ne $cfg.hosts)) {
      $prop = $cfg.hosts.PSObject.Properties[$hn]
      if ($null -ne $prop) { $h = $prop.Value }
    }
  } catch { $h = $null }
  return $h
}
function GetOpsRoot($cfg) {
  $h = GetHostCfg $cfg
  if (($null -ne $h) -and [string]$h.ecs_ops_root) { return [string]$h.ecs_ops_root }
  return [string]$cfg.ecs_ops_root
}
function GetEcsPRoot($cfg) {
  $h = GetHostCfg $cfg
  if (($null -ne $h) -and [string]$h.ecs_p_root) { return [string]$h.ecs_p_root }
  return [string]$cfg.ecs_p_root
}

function AddLedger([hashtable]$e) {
  try {
    $e['ts'] = (NowUtc)
    $line = ($e | ConvertTo-Json -Compress -Depth 5)
    Add-Content -LiteralPath $script:ledger -Value $line -Encoding UTF8
  } catch { }
}

function RecordCheck([string]$name, [string]$status, [string]$detail) {
  [void]$script:statusList.Add($status)
  Write-Host ("TA-PROBE check={0} status={1} detail={2}" -f $name, $status, $detail)
  AddLedger @{ host = $env:COMPUTERNAME; layer = 'probe'; check = $name; status = $status; action = 'none'; result = $detail }
}

function Invoke-ChildExitCode([string]$code, [int]$timeoutMs) {
  # Any touch of a WinFsp volume must happen in a short-lived child (iron rule 2), but a plain
  # Start-Process child inherits this process's redirected stdio handles. When the probe is itself run
  # with stdout redirected to a file, PowerShell 5.1 can abort that child's host teardown
  # (0xE0434352 / -532462766) and mask a fully green probe as a crash. A detached child with its own
  # (unread, output-free) pipes has no such coupling with the parent's stdio lifetime.
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = 'powershell.exe'
  $psi.Arguments = '-NoProfile -ExecutionPolicy Bypass -EncodedCommand ' + [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $proc = $null
  try {
    $proc = [System.Diagnostics.Process]::Start($psi)
    if (-not $proc.WaitForExit($timeoutMs)) {
      try { $proc.Kill() } catch { }
      try { $proc.Dispose() } catch { }
      return 2
    }
    $rc = $proc.ExitCode
    try { $proc.Dispose() } catch { }
    return $rc
  } catch {
    try { if ($null -ne $proc) { $proc.Dispose() } } catch { }
    return 1
  }
}

# ---- bootstrap ----
$script:cfg = LoadConfig $ConfigPath
$opsRoot = GetOpsRoot $script:cfg
$script:stateDir = Join-Path $opsRoot 'state'
$script:ledger = Join-Path $opsRoot 'ledger.jsonl'
try { New-Item -ItemType Directory -Force -Path $script:stateDir | Out-Null } catch { }
$statePath = Join-Path $script:stateDir 'probe-state.json'
$state = @{}
if (Test-Path -LiteralPath $statePath) {
  try {
    $obj = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($obj) { $obj.PSObject.Properties | ForEach-Object { $state[$_.Name] = $_.Value } }
  } catch { $state = @{} }
}

# ---- check: disks (L3 resource) ----
foreach ($dl in @('C','D','E')) {
  try {
    $v = Get-Volume -DriveLetter $dl -ErrorAction Stop
    $total = [double]$v.Size
    $free = [double]$v.SizeRemaining
    $used = 0.0
    if ($total -gt 0) { $used = [math]::Round(100.0 * ($total - $free) / $total, 1) }
    if ($used -ge [double]$script:cfg.disk.crit_pct) { RecordCheck ("disk_" + $dl) 'FAIL' ("used_pct=" + $used) }
    elseif ($used -ge [double]$script:cfg.disk.warn_pct) { RecordCheck ("disk_" + $dl) 'WARN' ("used_pct=" + $used) }
    else { RecordCheck ("disk_" + $dl) 'OK' ("used_pct=" + $used) }
  } catch {
    RecordCheck ("disk_" + $dl) 'UNKNOWN' 'get_volume_error'
  }
}

# ---- check: memory ----
try {
  $os = Get-CimInstance Win32_OperatingSystem
  $freeMb = [math]::Round([double]$os.FreePhysicalMemory / 1024.0, 0)
  if ($freeMb -lt [double]$script:cfg.probe.free_mem_min_mb) { RecordCheck 'mem' 'FAIL' ("free_mb=" + $freeMb) }
  else { RecordCheck 'mem' 'OK' ("free_mb=" + $freeMb) }
} catch { RecordCheck 'mem' 'UNKNOWN' 'cim_error' }

# ---- check: cpu ----
try {
  $cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
  if ($null -eq $cpu) { RecordCheck 'cpu' 'UNKNOWN' 'no_sample' }
  elseif ([double]$cpu -gt [double]$script:cfg.probe.cpu_max_pct) { RecordCheck 'cpu' 'FAIL' ("load_pct=" + $cpu) }
  else { RecordCheck 'cpu' 'OK' ("load_pct=" + $cpu) }
} catch { RecordCheck 'cpu' 'UNKNOWN' 'cim_error' }

# ---- check: sync channel (L4) ----
# Iron rule 2: never enumerate the P: volume in-process (a wedged WinFsp volume hangs the caller), so the
# exchange dir is listed by a short-lived child with a hard timeout. Test-Path alone is not enough: it
# answers True for a stale/empty directory while the channel is actually dead.
$syncOnP = Join-Path (GetEcsPRoot $script:cfg) ([string]$script:cfg.sync_dir_name)
$chCode = "try { if ([IO.Directory]::GetFileSystemEntries('" + ($syncOnP.Replace("'", "''")) + "').Length -gt 0) { exit 0 } else { exit 3 } } catch { exit 1 }"
$chExit = Invoke-ChildExitCode $chCode 30000
if ($chExit -eq 0) { RecordCheck 'pchannel' 'OK' 'sync_dir_visible_nonempty' }
elseif ($chExit -eq 3) { RecordCheck 'pchannel' 'FAIL' 'sync_dir_empty_CHANNEL_DOWN' }
elseif ($chExit -eq 2) { RecordCheck 'pchannel' 'FAIL' 'sync_dir_unlistable_CHANNEL_DOWN_timeout' }
else { RecordCheck 'pchannel' 'FAIL' 'sync_dir_unlistable_CHANNEL_DOWN' }
$script:channelOk = ($chExit -eq 0)

# ---- check: mount layer (drive letter / volume name / mount path / rclone daemon) ----
# Get-Volume cannot see WinFsp/rclone volumes (it reports MISSING), so the letter must be resolved through
# Win32_LogicalDisk. The letter alone proves nothing: the rclone mount process is the only server behind it.
# V3.9: mount targets are per-host, because the OLD box mounts a drive letter (W:) while the NEW box mounts
# a CN-named directory under C:\ and has no free letter. hosts.<COMPUTERNAME>.mount_require_letters /
# mount_require_paths override the top-level mount.require_letters / mount.require_paths.
$mntCfg = $script:cfg.mount
$hostCfg = GetHostCfg $script:cfg
function ResolveMountList($hostNode, [string]$hostKey, $topNode, [string]$topKey, $fallback) {
  $out = $null
  try {
    if (($null -ne $hostNode) -and ($null -ne $hostNode.PSObject.Properties[$hostKey])) {
      $out = @($hostNode.PSObject.Properties[$hostKey].Value)
    }
  } catch { $out = $null }
  if ($null -eq $out) {
    try {
      if (($null -ne $topNode) -and ($null -ne $topNode.PSObject.Properties[$topKey])) {
        $out = @($topNode.PSObject.Properties[$topKey].Value)
      }
    } catch { $out = $null }
  }
  if ($null -eq $out) { return @($fallback) }
  $res = @()
  foreach ($x in $out) { if ($null -ne $x -and [string]$x) { $res += [string]$x } }
  return $res
}
$mountLetters = @(ResolveMountList $hostCfg 'mount_require_letters' $mntCfg 'require_letters' @('W:'))
$mountPaths = @(ResolveMountList $hostCfg 'mount_require_paths' $mntCfg 'require_paths' @())
$mountVol = 'PC_WebArch'
if (($null -ne $mntCfg) -and [string]$mntCfg.volume_name) { $mountVol = [string]$mntCfg.volume_name }
$logDisks = @()
try { $logDisks = @(Get-CimInstance Win32_LogicalDisk -ErrorAction Stop) } catch { $logDisks = @() }
foreach ($ml in $mountLetters) {
  $dLetter = $ml.TrimEnd(':')
  $mKey = 'mount_' + $dLetter
  if ($logDisks.Count -eq 0) { RecordCheck $mKey 'UNKNOWN' 'cim_error'; continue }
  $hit = @($logDisks | Where-Object { [string]$_.DeviceID -eq ($dLetter + ':') })
  if ($hit.Count -eq 0) { RecordCheck $mKey 'FAIL' 'drive_letter_missing'; continue }
  $vn = [string]$hit[0].VolumeName
  if ($mountVol -and ($vn -ne $mountVol)) { RecordCheck $mKey 'FAIL' ("volume_name=" + $vn + " expected=" + $mountVol); continue }
  RecordCheck $mKey 'OK' ("volume=" + $vn)
}

# Directory-type mount points (the NEW box has no spare letter): existence is probed by a child process
# with a hard timeout, because a wedged WinFsp volume hangs any in-process Directory.Exists call.
$pathIdx = 0
foreach ($mp in $mountPaths) {
  $pathIdx = $pathIdx + 1
  $pKey = 'mount_path_' + [string]$pathIdx
  $pCode = "try { if ([IO.Directory]::Exists('" + ($mp.Replace("'", "''")) + "')) { exit 0 } else { exit 3 } } catch { exit 1 }"
  $pExit = Invoke-ChildExitCode $pCode 30000
  if ($pExit -eq 0) { RecordCheck $pKey 'OK' ('path_visible=' + $mp) }
  elseif ($pExit -eq 2) { RecordCheck $pKey 'FAIL' ('path_timeout_CHANNEL_DOWN=' + $mp) }
  elseif ($pExit -eq 3) { RecordCheck $pKey 'FAIL' ('path_missing=' + $mp) }
  else { RecordCheck $pKey 'FAIL' ('path_error=' + $mp) }
}

$rcLeaf = 'rclone.exe'
if (($null -ne $mntCfg) -and [string]$mntCfg.rclone_exe) { $rcLeaf = [string](Split-Path -Leaf ([string]$mntCfg.rclone_exe)) }
try {
  $rcProcs = @(Get-CimInstance Win32_Process -Filter ("Name='" + $rcLeaf.Replace("'", "''") + "'") -ErrorAction Stop |
    Where-Object { ([string]$_.CommandLine) -match '(\s|^)mount(\s|$)' })
  if ($rcProcs.Count -gt 0) { RecordCheck 'rclone' 'OK' ("mount_procs=" + $rcProcs.Count) }
  else { RecordCheck 'rclone' 'FAIL' 'no_rclone_mount_process' }
} catch { RecordCheck 'rclone' 'UNKNOWN' 'cim_error' }

# ---- check: manifest freshness (PC author + peer ECS readers) ----
# A silent PC outage or dropped tunnel leaves the last manifest on disk forever, so mtime age is the only
# liveness signal. Skipped when pchannel is already FAIL: a wedged volume would hang any further listing.
$pcMaxAge = 60
if (($null -ne $script:cfg.sync) -and ($null -ne $script:cfg.sync.pc_manifest_max_age_min)) { $pcMaxAge = [int]$script:cfg.sync.pc_manifest_max_age_min }
$peerMaxAge = 120
if (($null -ne $script:cfg.sync) -and ($null -ne $script:cfg.sync.peer_manifest_max_age_min)) { $peerMaxAge = [int]$script:cfg.sync.peer_manifest_max_age_min }
if (-not $script:channelOk) {
  RecordCheck 'pc_manifest' 'UNKNOWN' 'channel_down_skipped'
  RecordCheck 'peer_manifest' 'UNKNOWN' 'channel_down_skipped'
} else {
  try {
    $pcMf = Get-Item -LiteralPath (Join-Path $syncOnP 'manifest-pc.json') -ErrorAction Stop
    $pcAge = [math]::Round(((Get-Date) - $pcMf.LastWriteTime).TotalMinutes, 1)
    if ($pcAge -gt $pcMaxAge) { RecordCheck 'pc_manifest' 'WARN' ("age_min=" + $pcAge + " sla_min=" + $pcMaxAge) }
    else { RecordCheck 'pc_manifest' 'OK' ("age_min=" + $pcAge) }
  } catch { RecordCheck 'pc_manifest' 'FAIL' 'manifest_pc_missing' }
  try {
    $selfName = [string]$env:COMPUTERNAME
    $peerMf = @(Get-ChildItem -LiteralPath $syncOnP -Filter 'manifest-ecs-*.json' -File -ErrorAction Stop |
      Where-Object { $_.BaseName -ne ('manifest-ecs-' + $selfName) })
    if ($peerMf.Count -eq 0) { RecordCheck 'peer_manifest' 'WARN' 'no_peer_manifest' }
    else {
      $newest = @($peerMf | Sort-Object LastWriteTime -Descending)[0]
      $peerAge = [math]::Round(((Get-Date) - $newest.LastWriteTime).TotalMinutes, 1)
      if ($peerAge -gt $peerMaxAge) { RecordCheck 'peer_manifest' 'WARN' ("newest_min=" + $peerAge + " sla_min=" + $peerMaxAge) }
      else { RecordCheck 'peer_manifest' 'OK' ("newest_min=" + $peerAge + " peers=" + $peerMf.Count) }
    }
  } catch { RecordCheck 'peer_manifest' 'UNKNOWN' 'list_error' }
}

# ---- check: services (L2/L3) with strike / backoff / breaker ----
foreach ($svc in @($script:cfg.services)) {
  $name = [string]$svc.name
  $key = "svc_" + $name
  $s = Get-Service -Name $name -ErrorAction SilentlyContinue
  if ($null -eq $s) { RecordCheck $key 'UNKNOWN' 'service_not_found'; continue }
  if ($s.Status -eq 'Running') {
    $state["strikes_" + $key] = 0
    RecordCheck $key 'OK' 'running'
    continue
  }
  if (-not [bool]$svc.monitor) { continue }
  $strikes = 0
  if ($state.ContainsKey("strikes_" + $key)) { $strikes = [int]$state["strikes_" + $key] }
  $strikes = $strikes + 1
  $state["strikes_" + $key] = $strikes
  if (-not [bool]$svc.auto_restart) {
    RecordCheck $key 'FAIL' ("stopped_observe_only strikes=" + $strikes)
    continue
  }
  if ($state.ContainsKey('breaker_open') -and [bool]$state['breaker_open']) {
    RecordCheck $key 'ESCALATE' 'breaker_open_no_action'
    continue
  }
  if ($strikes -lt [int]$script:cfg.probe.strike_max) {
    RecordCheck $key 'FAIL' ("stopped_strikes=" + $strikes + "/" + [string]$script:cfg.probe.strike_max)
    continue
  }
  $lastRep = 0
  if ($state.ContainsKey('last_repair_epoch')) { $lastRep = [long]$state['last_repair_epoch'] }
  $nowEp = [long][double](Get-Date -UFormat %s)
  $idx = 0
  if ($state.ContainsKey('backoff_idx')) { $idx = [int]$state['backoff_idx'] }
  $bl = @($script:cfg.probe.backoff_sec)
  if ($idx -ge $bl.Count) { $idx = $bl.Count - 1 }
  $wait = [long]$bl[$idx]
  if (($nowEp - $lastRep) -lt $wait) {
    RecordCheck $key 'FAIL' ("stopped_backoff_wait_sec=" + $wait)
    continue
  }
  if ($DryRun) {
    RecordCheck $key 'FAIL' 'dryrun_would_restart'
    continue
  }
  try {
    Restart-Service -Name $name -Force -ErrorAction Stop
  } catch {
    AddLedger @{ host = $env:COMPUTERNAME; layer = 'repair'; check = $key; status = 'FAIL'; action = 'restart'; result = 'restart_error' }
    RecordCheck $key 'FAIL' 'restart_error'
    continue
  }
  $state['last_repair_epoch'] = $nowEp
  $state['backoff_idx'] = $idx + 1
  $ok = $true
  foreach ($d in @($script:cfg.probe.verify_delays_sec)) {
    Start-Sleep -Seconds ([int]$d)
    $s2 = Get-Service -Name $name -ErrorAction SilentlyContinue
    if (-not ($s2 -and $s2.Status -eq 'Running')) { $ok = $false; break }
  }
  if ($ok) {
    $state["strikes_" + $key] = 0
    $state['backoff_idx'] = 0
    $state['ineffective_streak'] = 0
    AddLedger @{ host = $env:COMPUTERNAME; layer = 'repair'; check = $key; status = 'OK'; action = 'restart'; result = 'effective' }
    RecordCheck $key 'REPAIRED' 'restart_verified'
  } else {
    $ineff = 0
    if ($state.ContainsKey('ineffective_streak')) { $ineff = [int]$state['ineffective_streak'] }
    $ineff = $ineff + 1
    $state['ineffective_streak'] = $ineff
    AddLedger @{ host = $env:COMPUTERNAME; layer = 'repair'; check = $key; status = 'FAIL'; action = 'restart'; result = 'ineffective' }
    if ($ineff -ge [int]$script:cfg.probe.breaker_limit) {
      $state['breaker_open'] = $true
      try { Set-Content -LiteralPath (Join-Path $script:stateDir 'ESCALATE.flag') -Value (NowUtc) -Encoding UTF8 } catch { }
      RecordCheck $key 'ESCALATE' ("ineffective_streak=" + $ineff)
    } else {
      RecordCheck $key 'FAIL' ("restart_ineffective=" + $ineff)
    }
  }
}

# ---- persist state, summary, exit code ----
try { $state | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $statePath -Encoding UTF8 } catch { }
$fails = @($script:statusList | Where-Object { $_ -eq 'FAIL' -or $_ -eq 'ESCALATE' }).Count
$esc = @($script:statusList | Where-Object { $_ -eq 'ESCALATE' }).Count
# Machine-readable verdict on disk (V3.6). The caller deletes this file before launching the probe,
# so its presence means "this run finished the full check list". That keeps the verdict trustworthy
# even when the PS 5.1 host aborts its stdio teardown (0xE0434352) and the exit code is unusable.
try {
  $result = [ordered]@{ ts = (NowUtc); host = [string]$env:COMPUTERNAME; checks = $script:statusList.Count; fails = $fails; escalations = $esc; dryrun = [bool]$DryRun }
  $result | ConvertTo-Json -Compress | Set-Content -LiteralPath (Join-Path $script:stateDir 'probe-result.json') -Encoding UTF8
} catch { }
Write-Host ("TA-PROBE-SUMMARY checks={0} fails={1} escalations={2} dryrun={3}" -f $script:statusList.Count, $fails, $esc, [bool]$DryRun)
# [Environment]::Exit instead of `exit`: PowerShell 5.1 has been observed to abort its own host
# teardown (0xE0434352 / -532462766) when the inherited stdio handle is already gone, which would
# mask a fully green probe as a crash. Flush first so no buffered output is lost.
$code = 0
if ($esc -gt 0) { $code = 2 }
elseif ($fails -gt 0) { $code = 1 }
try { [Console]::Out.Flush(); [Console]::Error.Flush() } catch { }
[Environment]::Exit($code)
