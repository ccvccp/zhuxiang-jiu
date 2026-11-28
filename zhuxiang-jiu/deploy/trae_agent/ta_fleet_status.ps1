# ta_fleet_status.ps1 -- read-only fleet dashboard for 3-4 concurrent TRAE sessions (V1.0)
# Runs on the PC (real local disk). Never enumerates the rclone mount (iron rule 2).
# Reads only the artifacts ta_guard/ta_daemon publish into <pc_root>\.trae-sync, so it needs no
# SSH/WinRM reachability to any ECS box.
# Exit: 0 fresh and consistent / 1 stale or drift / 2 PC manifest missing or sync dir absent.
param(
  [string]$ConfigPath = "",
  [int]$MaxAgeMin = 90
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot 'ta_config.json' }

function NowUtc { return (Get-Date).ToUniversalTime() }
function ReadJson([string]$p) {
  $t = [System.IO.File]::ReadAllText($p, [System.Text.Encoding]::UTF8)
  return ($t.TrimStart([char]0xFEFF) | ConvertFrom-Json)
}
function AgeMin([string]$p) {
  return [math]::Round(((NowUtc) - ([System.IO.File]::GetLastWriteTimeUtc($p))).TotalMinutes, 1)
}
function FileCount([string]$p) {
  $o = $null
  try { $o = ReadJson $p } catch { return -1 }
  if ($null -eq $o -or $null -eq $o.files) { return 0 }
  return @($o.files).Count
}

$cfg = ReadJson $ConfigPath
$root = [string]$cfg.pc_root
$sync = Join-Path $root ([string]$cfg.sync_dir_name)
Write-Host ('TA-FLEET sync=' + $sync + ' max_age_min=' + $MaxAgeMin)
if (-not [IO.Directory]::Exists($sync)) {
  Write-Host 'TA-FLEET status=FAIL detail=sync_dir_missing'
  exit 2
}

$rc = 0
$now = NowUtc

# ---- 1. PC manifest (single producer) ----
$pcPath = Join-Path $sync 'manifest-pc.json'
$pcCount = 0
$pcAge = -1
if ([IO.File]::Exists($pcPath)) {
  $pcCount = FileCount $pcPath
  $pcAge = AgeMin $pcPath
  $stale = ($pcAge -gt $MaxAgeMin)
  Write-Host ('TA-FLEET host=PC role=manifest files={0} age_min={1} stale={2}' -f $pcCount, $pcAge, $stale)
  if ($stale) { $rc = 1 }
} else {
  Write-Host 'TA-FLEET host=PC role=manifest MISSING manifest-pc.json'
  $rc = 2
}

# ---- 2. ECS manifests (one per host, host-suffixed) ----
$ecsFiles = @(Get-ChildItem -LiteralPath $sync -Filter 'manifest-ecs-*.json' -File -ErrorAction SilentlyContinue)
if ($ecsFiles.Count -eq 0) {
  Write-Host 'TA-FLEET host=ECS detail=no_manifest_ecs'
  if ($rc -eq 0) { $rc = 1 }
}
foreach ($f in $ecsFiles) {
  $hostTag = $f.Name.Substring(13, $f.Name.Length - 13 - 5)
  $cnt = FileCount $f.FullName
  $age = AgeMin $f.FullName
  $delta = 0
  if ($pcCount -gt 0 -and $cnt -ge 0) { $delta = $pcCount - $cnt }
  $stale = ($age -gt $MaxAgeMin)
  Write-Host ('TA-FLEET host={0} role=remote-manifest files={1} delta_vs_pc={2} age_min={3} stale={4}' -f $hostTag, $cnt, $delta, $age, $stale)
  if ($stale) { $rc = 1 }
}

# ---- 3. canary / ack inventory ----
$canaries = @(Get-ChildItem -LiteralPath $sync -Filter 'canary-*.txt' -File -ErrorAction SilentlyContinue)
$acks = @(Get-ChildItem -LiteralPath $sync -Filter 'ack-*.txt' -File -ErrorAction SilentlyContinue)
foreach ($c in $canaries) {
  $id = $c.BaseName.Substring(7)
  $answers = @($acks | Where-Object { $_.Name -like ('ack-' + $id + '-*.txt') })
  $who = @($answers | ForEach-Object { $_.BaseName.Substring(4 + $id.Length + 1) })
  $ansAge = 999
  if ($answers.Count -gt 0) {
    $ansAge = [math]::Round(((NowUtc) - (($answers | Measure-Object -Property LastWriteTimeUtc -Minimum).Minimum)).TotalMinutes, 1)
  }
  Write-Host ('TA-FLEET canary={0} responders={1} answer_age_min={2}' -f $id, ($(if ($who.Count) { $who -join '/' } else { 'NONE' })), $ansAge)
  if ($who.Count -eq 0 -and (AgeMin $c.FullName) -gt 5) { $rc = 1 }
}

# ---- 4. latest diff report per producing host ----
$reports = @(Get-ChildItem -LiteralPath (Join-Path $sync 'reports') -Filter 'diff-*.txt' -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 12)
$seen = @{}
foreach ($rep in $reports) {
  $first = ''
  try { $first = (Get-Content -LiteralPath $rep.FullName -TotalCount 1) } catch { }
  $who = 'unknown'
  if ($first -match 'manifest-ecs-([^.]+)\.json') { $who = $Matches[1] }
  if ($seen.ContainsKey($who)) { continue }
  $seen[$who] = $true
  $sum = ''
  try { $sum = (Select-String -LiteralPath $rep.FullName -Pattern 'TA-DIFF-SUMMARY' | Select-Object -Last 1).Line } catch { }
  $div = 0
  if ($sum -match 'diverged=(\d+)') { $div = [int]$Matches[1] }
  $age = [math]::Round(((NowUtc) - $rep.LastWriteTimeUtc).TotalMinutes, 1)
  Write-Host ('TA-FLEET host={0} role=diff age_min={1} diverged={2} report={3}' -f $who, $age, $div, $rep.Name)
  if ($div -gt 0 -and $rc -eq 0) { $rc = 1 }
  if ($sum) { Write-Host ('TA-FLEET   ' + $sum.Trim()) }
}

# ---- 5. ledger canary samples (p95 roundtrip vs SLA) ----
$ledger = Join-Path $sync 'ledger-pc.jsonl'
if ([IO.File]::Exists($ledger)) {
  $lines = @(Get-Content -LiteralPath $ledger -Encoding UTF8)
  $samples = @()
  foreach ($l in $lines) {
    try {
      $j = $l | ConvertFrom-Json
      if ([string]$j.kind -eq 'canary' -and [string]$j.status -eq 'OK') { $samples += [long]$j.roundtrip_ms }
    } catch { }
  }
  $p95 = -1
  if ($samples.Count -ge 5) {
    $sorted = @($samples | Sort-Object)
    $p95 = [long]$sorted[[math]::Floor(0.95 * ($sorted.Count - 1))]
  }
  Write-Host ('TA-FLEET ledger_pc lines={0} canary_ok={1} p95_ms={2} sla_ms={3}' -f $lines.Count, $samples.Count, $p95, [string]$cfg.sync.lag_sla_ms)
  if ($p95 -gt [long]$cfg.sync.lag_sla_ms) { $rc = 1 }
}

# ---- 6. shared-dir hygiene (unsuffixed leftovers from V3.5) ----
# V3.6 naming: manifest-ecs-<HOST>.json and ack-<id>-<HOST>.txt. Canary files stay unsuffixed
# (the PC is their single producer), so only the ECS manifest and host-less acks are leftovers.
$legacy = @(Get-ChildItem -LiteralPath $sync -File -ErrorAction SilentlyContinue | Where-Object {
  ($_.Name -eq 'manifest-ecs.json') -or
  ($_.Name -match '^ack-.+\.txt$' -and (($_.BaseName -split '-').Count -lt 3))
})
$legacyCount = $legacy.Count
if ($legacyCount -gt 0) { Write-Host ('TA-FLEET legacy_artifacts=' + (($legacy | ForEach-Object { $_.Name }) -join ',')) }

Write-Host ('TA-FLEET-SUMMARY pc_files={0} ecs_hosts={1} canaries={2} legacy={3} rc={4}' -f $pcCount, $ecsFiles.Count, $canaries.Count, $legacyCount, $rc)
exit $rc
