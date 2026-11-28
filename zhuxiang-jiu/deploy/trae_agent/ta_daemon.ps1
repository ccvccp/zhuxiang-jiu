# ta_daemon.ps1 -- CloudGround Guardian orchestrator (V3.5)
# Scheduled every 5 minutes on ECS (task: tra_agent_daemon). Pure ASCII. PS 5.1.
# Steps: 0) toolchain self-update  1) ack canaries  2) probe  3) periodic manifest+diff
#        4) optional bounded evolve.
param(
  [string]$ConfigPath = "",
  [switch]$Evolve,
  [switch]$NoGuard,
  [switch]$NoSelfUpdate
)

$ErrorActionPreference = 'Continue'
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot 'ta_config.json' }

function NowUtc { return (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') }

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

$cfg = (Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json)
$opsRoot = GetOpsRoot $cfg
$stateDir = Join-Path $opsRoot 'state'
try { New-Item -ItemType Directory -Force -Path $stateDir | Out-Null } catch { }

Write-Host ("TA-DAEMON start ts={0} host={1} evolve={2}" -f (NowUtc), $env:COMPUTERNAME, [bool]$Evolve)

$guardPs = Join-Path $PSScriptRoot 'ta_guard.ps1'
$probePs = Join-Path $PSScriptRoot 'ta_probe.ps1'

# step 0: toolchain self-update (parity with the PC mirror). Mount-free by design: candidates are
# pulled with `rclone copyto` over SFTP, never through the WinFsp volume, so a wedged mount cannot
# hang the daemon. Fail-closed: unknown metadata, a failed download, a parse error or a hash equal
# to the local file all leave the live toolchain untouched.
$suApplied = @()
if ((-not $NoSelfUpdate) -and ($null -ne $cfg.self_update) -and [bool]$cfg.self_update.enabled) {
  try {
    $suFiles = @($cfg.self_update.files)
    $suSub = ([string]$cfg.self_update.src_subdir).Replace('\', '/')
    $suRoot = ''
    $suRc = ''
    if ($null -ne $cfg.sync_remote) {
      $suRoot = [string]$cfg.sync_remote.remote_root
      $suRc = [string]$cfg.sync_remote.rclone_path
    }
    if (-not $suRc) { $suRc = 'C:\mnt\rclone\rclone.exe' }
    if (($suFiles.Count -gt 0) -and $suSub -and $suRoot -and (Test-Path -LiteralPath $suRc)) {
      # Exactly one extra round trip: the whole toolchain directory in a single lsjson call.
      $suDir = $suRoot + '/' + $suSub
      $suMeta = @()
      try {
        $suRaw = @(& $suRc lsjson $suDir --timeout 60s --contimeout 10s --retries 1 --low-level-retries 2 2>$null)
        if ($LASTEXITCODE -eq 0) {
          # PS 5.1 unwraps a JSON array to ONE object, so assign first and re-wrap.
          $suParsed = ($suRaw -join "`n") | ConvertFrom-Json
          if ($null -ne $suParsed) { $suMeta = @($suParsed) }
        }
      } catch { $suMeta = @() }
      if ($suMeta.Count -gt 0) {
        # Scratch space must live outside the ops tree: the service token can create FILES under
        # E:\ops\trae_agent but not DIRECTORIES (filtered Administrators token). %TEMP% is writable.
        $suTmp = Join-Path $env:TEMP ('ta_su_' + [string]$PID)
        try { New-Item -ItemType Directory -Force -Path $suTmp -ErrorAction Stop | Out-Null } catch { $suTmp = '' }
        if (-not $suTmp) {
          # No scratch dir => never download: the live toolchain stays exactly as it is (fail-closed).
          $suFiles = @()
          Write-Host 'TA-SELFUPDATE skipped tmpdir_unavailable'
        }
        $suTs = Get-Date -Format 'yyyyMMddHHmmss'
        foreach ($f in $suFiles) {
          $name = [string]$f
          if (-not $name) { continue }
          $localPath = Join-Path $PSScriptRoot $name
          # Never create a file this host never had: first placement belongs to the bootstrap.
          if (-not (Test-Path -LiteralPath $localPath)) { continue }
          $m = @($suMeta | Where-Object { [string]$_.Name -eq $name })
          if ($m.Count -lt 1) { continue }
          $rTime = [datetime]::MinValue
          try { $rTime = ([datetime]$m[0].ModTime).ToUniversalTime() } catch { continue }
          $lItem = Get-Item -LiteralPath $localPath
          # Age gate: a mirror copy that is not strictly newer is NEVER allowed to overwrite the local
          # file, so an unpushed local edit can not be silently rolled back to the older mirror copy.
          if ($rTime -le $lItem.LastWriteTimeUtc.AddSeconds(5)) { continue }
          $cand = Join-Path $suTmp ($name + '.new')
          Remove-Item -LiteralPath $cand -Force -ErrorAction SilentlyContinue
          $rcSu = 1
          try {
            & $suRc copyto ($suDir + '/' + $name) $cand --inplace --timeout 60s --contimeout 10s --retries 1 --low-level-retries 2 --transfers 1 2>$null | Out-Null
            $rcSu = $LASTEXITCODE
          } catch { $rcSu = 1 }
          if (($rcSu -ne 0) -or (-not (Test-Path -LiteralPath $cand))) {
            Remove-Item -LiteralPath $cand -Force -ErrorAction SilentlyContinue
            continue
          }
          $hNew = ''
          $hOld = ''
          try {
            $hNew = (Get-FileHash -LiteralPath $cand -Algorithm SHA256).Hash
            $hOld = (Get-FileHash -LiteralPath $localPath -Algorithm SHA256).Hash
          } catch { $hNew = ''; $hOld = '' }
          if ((-not $hNew) -or ($hNew -eq $hOld)) {
            Remove-Item -LiteralPath $cand -Force -ErrorAction SilentlyContinue
            continue
          }
          # Validate BEFORE the swap: a torn or truncated mirror write must never reach the live toolchain.
          $suValid = $false
          if ($name -like '*.json') {
            try {
              $cj = (Get-Content -LiteralPath $cand -Raw -Encoding UTF8) | ConvertFrom-Json
              if ([string]$cj.version) { $suValid = $true }
            } catch { $suValid = $false }
          } else {
            try {
              $tok = $null; $perr = $null
              [void][System.Management.Automation.Language.Parser]::ParseFile($cand, [ref]$tok, [ref]$perr)
              if (@($perr).Count -eq 0) { $suValid = $true }
            } catch { $suValid = $false }
          }
          if (-not $suValid) {
            Remove-Item -LiteralPath $cand -Force -ErrorAction SilentlyContinue
            continue
          }
          Copy-Item -LiteralPath $localPath -Destination ($localPath + '.bak-' + $suTs) -Force
          Move-Item -LiteralPath $cand -Destination $localPath -Force
          $suApplied += $name
        }
        if ($suTmp) { Remove-Item -LiteralPath $suTmp -Recurse -Force -ErrorAction SilentlyContinue }
      }
    }
    if ($suApplied.Count -eq 0) {
      Write-Host 'TA-SELFUPDATE no_change'
    } else {
      try {
        $suEntry = @{ ts = (NowUtc); host = $env:COMPUTERNAME; layer = 'selfupdate'; check = 'toolchain'; status = 'OK'; action = 'replace'; result = ('files=' + ($suApplied -join ',')) }
        Add-Content -LiteralPath (Join-Path $opsRoot 'ledger.jsonl') -Value ($suEntry | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
      } catch { }
      Write-Host ('TA-SELFUPDATE applied ' + ($suApplied -join ','))
    }
  } catch { Write-Host 'TA-SELFUPDATE skipped fail_closed' }
}

# step 1: ack pending canaries (L4 channel service)
try {
  & powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Ack -Side ECS -ConfigPath $ConfigPath
} catch { Write-Host 'TA-DAEMON ack_error' }

# step 2: five-layer probe (cross-process so Write-Host is captured by caller, N11 L2.6)
# The child must NOT inherit this process's stdio. When the daemon itself runs with stdout redirected to
# a file (the normal scheduled-task path), an inheriting child has been observed to abort its own host
# teardown with 0xE0434352 / -532462766 while its output is already complete. A child started with its
# own redirected pipes has no such coupling, so the exit code becomes trustworthy again. The
# SUMMARY-based recovery below is kept as fail-closed defence in depth.
$probeExit = -1
$probeOut = @()
$probeErr = @()
$resultPath = Join-Path $stateDir 'probe-result.json'
# On-disk verdict is the authority (V3.6). Delete it first so a stale file from an earlier cycle can
# never be mistaken for this run's result.
try { Remove-Item -LiteralPath $resultPath -Force -ErrorAction SilentlyContinue } catch { }
try {
  # stdout/stderr go to files and the exit code is read from the pass-thru object, so the probe never
  # holds a pipe handle of this (file-redirecting) parent. Measured on this host: Start-Process
  # -PassThru -Wait -RedirectStandardOutput yields a usable ExitCode, unlike the pipe-inherit variant
  # which aborted host teardown with 0xE0434352 / -532462766 and reported a bogus code.
  $pOutFile = Join-Path $env:TEMP ('ta_probe_out_' + [string]$PID + '.log')
  $pErrFile = $pOutFile + '.err'
  Remove-Item -LiteralPath $pOutFile -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $pErrFile -Force -ErrorAction SilentlyContinue
  $pArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $probePs, '-ConfigPath', $ConfigPath)
  $pp = Start-Process -FilePath 'powershell.exe' -ArgumentList $pArgs -RedirectStandardOutput $pOutFile -RedirectStandardError $pErrFile -WindowStyle Hidden -PassThru -Wait
  if ($null -ne $pp -and $null -ne $pp.ExitCode) { $probeExit = [int]$pp.ExitCode }
  if (Test-Path -LiteralPath $pOutFile) {
    try { $probeOut = @(Get-Content -LiteralPath $pOutFile -Encoding UTF8) } catch { $probeOut = @() }
  }
  if (Test-Path -LiteralPath $pErrFile) {
    try { $probeErr = @(Get-Content -LiteralPath $pErrFile -Encoding UTF8 | Where-Object { [string]$_ -ne '' }) } catch { $probeErr = @() }
  }
} catch { Write-Host 'TA-DAEMON probe_error' }
foreach ($pl in $probeOut) { Write-Host ([string]$pl) }

# Primary verdict: the result file the probe writes after its full check list. PS 5.1 can abort its own
# host teardown (0xE0434352 / -532462766) after every check and every stdout line are complete, so the
# process exit code alone is not trustworthy. The file exists only when the run reached the verdict.
$verdictOk = $false
if (Test-Path -LiteralPath $resultPath) {
  try {
    $rr = Get-Content -LiteralPath $resultPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (($null -ne $rr) -and ($null -ne $rr.fails) -and ($null -ne $rr.escalations)) {
      if ([int]$rr.escalations -gt 0) { $probeExit = 2 } elseif ([int]$rr.fails -gt 0) { $probeExit = 1 } else { $probeExit = 0 }
      $verdictOk = $true
      if (($null -ne $pp) -and ($null -ne $pp.ExitCode) -and ([int]$pp.ExitCode -ne $probeExit)) {
        # Known benign: child stdio teardown abort after a complete run. One marker line only, no body noise.
        Write-Host ('TA-DAEMON probe_teardown_anomaly_ignored code=' + [string]$pp.ExitCode + ' verdict=' + [string]$probeExit)
      }
    }
  } catch { $verdictOk = $false }
}
if (-not $verdictOk) {
  # Fail-closed fallbacks: raw exit code first, then the last SUMMARY line.
  foreach ($el in $probeErr) { Write-Host ([string]$el) }
  if ($probeExit -lt 0) {
    $sumLine = ''
    $hits = @($probeOut | Where-Object { [string]$_ -like 'TA-PROBE-SUMMARY*' })
    if ($hits.Count -gt 0) { $sumLine = [string]$hits[$hits.Count - 1] }
    if ($sumLine -match 'escalations=[1-9]') { $probeExit = 2 }
    elseif ($sumLine -match 'fails=[1-9]') { $probeExit = 1 }
    elseif ($sumLine -match 'fails=0\s+escalations=0') { $probeExit = 0 }
  }
  if ($probeExit -ge 0) {
    Write-Host ('TA-DAEMON probe_exit_anomaly_recovered exit=' + [string]$probeExit)
  } else {
    Write-Host 'TA-DAEMON probe_exit_anomaly_unresolved'
  }
}
try { (@($probeOut) + @($probeErr)) | Set-Content -LiteralPath (Join-Path $stateDir 'probe-last.log') -Encoding UTF8 } catch { }

# step 3: periodic consistency check (L5), every 6th cycle (~30 min)
# Iron rule 2: never enumerate the P: volume. The ECS view is therefore built by RemoteManifest
# (rclone remote-direct lsjson over SFTP, no mount) and published to the exchange dir, then
# Diff classifies drift into the four buckets. Verify stays as the rotating SHA256 spot-check.
$counterFile = Join-Path $stateDir 'guard-counter.txt'
$n = 0
if (Test-Path -LiteralPath $counterFile) {
  try { $n = [int](Get-Content -LiteralPath $counterFile -Raw).Trim() } catch { $n = 0 }
}
$n = $n + 1
try { Set-Content -LiteralPath $counterFile -Value $n -Encoding UTF8 } catch { }
if ((-not $NoGuard) -and (($n % 6) -eq 1)) {
  # 3a: build the ECS view from rclone remote-direct enumeration (never the mount).
  $rmExit = -1
  try {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode RemoteManifest -Side ECS -ConfigPath $ConfigPath
    $rmExit = $LASTEXITCODE
    if ($rmExit -ne 0) { Write-Host ("TA-DAEMON remote_manifest_exit={0} skip_diff" -f $rmExit) }
  } catch { Write-Host 'TA-DAEMON remote_manifest_error skip_diff' }
  # 3b: four-way drift classification, only when a fresh ECS view exists (fail-closed otherwise).
  if ($rmExit -eq 0) {
    try {
      & powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Diff -Side ECS -ConfigPath $ConfigPath
      $diffExit = $LASTEXITCODE
      # Diff result must be auditable: exit 4 = nothing byte-verified (size-only comparison), a WARN,
      # never silently treated as "consistent".
      try {
        $dStatus = 'OK'
        if ($diffExit -eq 1) { $dStatus = 'FAIL' }
        elseif ($diffExit -eq 4) { $dStatus = 'WARN' }
        elseif ($diffExit -ne 0) { $dStatus = 'INDETERMINATE' }
        $dEntry = @{ ts = (NowUtc); host = $env:COMPUTERNAME; layer = 'diff'; check = 'consistency'; status = $dStatus; action = 'none'; result = ('diff_exit=' + [string]$diffExit) }
        Add-Content -LiteralPath (Join-Path $opsRoot 'ledger.jsonl') -Value ($dEntry | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
      } catch { }
      if ($diffExit -ne 0) { Write-Host ("TA-DAEMON diff_exit={0}" -f $diffExit) }
    } catch { Write-Host 'TA-DAEMON diff_error' }
  }
  # 3c: rotating single-file SHA256 spot-check against manifest-pc.json.
  try {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Verify -Side ECS -ConfigPath $ConfigPath
  } catch { Write-Host 'TA-DAEMON verify_error' }
  # 3d: fleet generation audit. A node whose toolchain predates step 0 self-update can never
  # upgrade itself, so its own Diff reports "consistent" while every hash is unavailable.
  # Outside view: read every manifest-*.json in the shared dir and flag legacy / low sha
  # coverage / stale / missing nodes. exit 2 => WARN (needs a human bootstrap on that node).
  try {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Fleet -Side ECS -ConfigPath $ConfigPath
    $flExit = $LASTEXITCODE
    try {
      $flStatus = 'OK'
      if ($flExit -eq 2) { $flStatus = 'WARN' }
      elseif ($flExit -ne 0) { $flStatus = 'INDETERMINATE' }
      $flEntry = @{ ts = (NowUtc); host = $env:COMPUTERNAME; layer = 'fleet'; check = 'node_generation'; status = $flStatus; action = 'none'; result = ('fleet_exit=' + [string]$flExit) }
      Add-Content -LiteralPath (Join-Path $opsRoot 'ledger.jsonl') -Value ($flEntry | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
    } catch { }
    if ($flExit -ne 0) { Write-Host ("TA-DAEMON fleet_exit={0}" -f $flExit) }
  } catch { Write-Host 'TA-DAEMON fleet_error' }
}

# step 4: bounded self-healing evolution (fail-closed: any error => skipped)
if ($Evolve) {
  try {
    $ledgerEcs = Join-Path $opsRoot 'ledger.jsonl'
    $ledgerPc = Join-Path (Join-Path (GetEcsPRoot $cfg) ([string]$cfg.sync_dir_name)) 'ledger-pc.jsonl'
    $samples = New-Object System.Collections.ArrayList
    if (Test-Path -LiteralPath $ledgerPc) {
      Get-Content -LiteralPath $ledgerPc -Encoding UTF8 | ForEach-Object {
        try {
          $j = $_ | ConvertFrom-Json
          if ([string]$j.kind -eq 'canary' -and [string]$j.status -eq 'OK') { [void]$samples.Add([long]$j.roundtrip_ms) }
        } catch { }
      }
    }
    $repTotal = 0; $repEff = 0
    if (Test-Path -LiteralPath $ledgerEcs) {
      Get-Content -LiteralPath $ledgerEcs -Encoding UTF8 | ForEach-Object {
        try {
          $j = $_ | ConvertFrom-Json
          if ([string]$j.layer -eq 'repair' -and [string]$j.action -eq 'restart') {
            $repTotal++
            if ([string]$j.result -eq 'effective') { $repEff++ }
          }
        } catch { }
      }
    }
    $changes = New-Object System.Collections.ArrayList
    $bStrike = @($cfg.evolve_bounds.strike_max)
    $bLag = @($cfg.evolve_bounds.lag_sla_ms)
    # R1: too many ineffective repairs -> raise strike threshold (conservative direction only)
    if ($repTotal -ge 3 -and (($repEff / [double]$repTotal) -lt 0.5) -and ([int]$cfg.probe.strike_max -lt [int]$bStrike[1])) {
      $cfg.probe.strike_max = [int]$cfg.probe.strike_max + 1
      [void]$changes.Add(('R1 strike_max -> ' + [string]$cfg.probe.strike_max))
    }
    # R2/R3: lag SLA adaptation from canary P95
    if ($samples.Count -ge 5) {
      $sorted = @($samples | Sort-Object)
      $p95 = [long]$sorted[[math]::Floor(0.95 * ($sorted.Count - 1))]
      if ($p95 -gt [long]$cfg.sync.lag_sla_ms) {
        $nv = [math]::Min([long]$bLag[1], [long]($p95 * 1.2))
        if ($nv -ne [long]$cfg.sync.lag_sla_ms) {
          $cfg.sync.lag_sla_ms = $nv
          [void]$changes.Add(('R2 lag_sla_ms -> ' + [string]$nv))
        }
      } elseif ($p95 -lt ([long]$cfg.sync.lag_sla_ms / 2)) {
        $nv = [math]::Max([long]$bLag[0], [long]([long]$cfg.sync.lag_sla_ms * 0.8))
        if ($nv -ne [long]$cfg.sync.lag_sla_ms) {
          $cfg.sync.lag_sla_ms = $nv
          [void]$changes.Add(('R3 lag_sla_ms -> ' + [string]$nv))
        }
      }
    }
    if ($changes.Count -eq 0) {
      Write-Host ('TA-EVOLVE no_change rep_total=' + [string]$repTotal + ' canary_samples=' + [string]$samples.Count)
    } else {
      # backup before write (hard rule), then rewrite config, then audit report
      $bak = $ConfigPath + '.bak-' + (Get-Date -Format 'yyyyMMddHHmmss')
      Copy-Item -LiteralPath $ConfigPath -Destination $bak
      $cfg | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $ConfigPath -Encoding UTF8
      $evo = Join-Path $opsRoot 'EVOLUTION.md'
      $line = ("- {0} changes=[{1}] rep_total={2} rep_eff={3} canary_samples={4}" -f (NowUtc), ($changes -join '; '), [string]$repTotal, [string]$repEff, [string]$samples.Count)
      Add-Content -LiteralPath $evo -Value $line -Encoding UTF8
      try {
        $entry = @{ ts = (NowUtc); kind = 'evolve'; changes = ($changes -join '; ') }
        Add-Content -LiteralPath $ledgerEcs -Value ($entry | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
      } catch { }
      Write-Host ('TA-EVOLVE applied ' + ($changes -join '; '))
    }
  } catch {
    Write-Host 'TA-EVOLVE skipped fail_closed (ledger or config error)'
  }
}

Write-Host ("TA-DAEMON done probe_exit={0} cycle={1}" -f $probeExit, $n)
exit 0
