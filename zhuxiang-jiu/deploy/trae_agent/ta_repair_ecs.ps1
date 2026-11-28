# ta_repair_ecs.ps1 -- idempotent repair for a FROZEN ECS toolchain (V3.11)
#
# Failure it fixes: a box whose ops copy predates self-update (its daemon has no step 0, its
# manifest carries no stale/host fields) can never upgrade itself -- the daemon it runs is the
# frozen one. Run this ONCE on such a box (Aliyun ECS console -> Send Command, or elevated PS).
# After that, step 0 keeps the toolchain current and this script only re-asserts the schedule.
#
# What it does (every stage idempotent, -DryRun only reports):
#   1 locate the PC mount root and the deploy dir inside it
#   2 validate source config (JSON) and every .ps1 (parser) BEFORE touching the live copy
#   3 back up + replace changed files in the ops root
#   4 (re)register tra_agent_daemon: SYSTEM, every N minutes, IgnoreNew, no battery gate
#   5 run one RemoteManifest round to prove the new toolchain writes a current-generation manifest
#
# Exit: 0 ok / 1 mount or deploy dir not found / 2 source validation failed
#       3 copy failed / 4 task registration failed / 5 proof round failed
#
# Pure ASCII on purpose: PS 5.1 parses BOM-less UTF-8 as ANSI, so paths carrying Chinese
# characters are assembled from code points instead of literals.

param(
  [string]$OpsRoot = '',
  [string]$MountRoot = '',
  [string]$SrcSub = 'zhuxiang-jiu\deploy\trae_agent',
  [int]$IntervalMinutes = 5,
  [switch]$DryRun
)

$ErrorActionPreference = 'Continue'
$script:dry = [bool]$DryRun
$script:cnDir = -join ([char]0x7F51, [char]0x7AD9, [char]0x67B6, [char]0x6784, [char]0x8BBE, [char]0x8BA1)
$script:files = @('ta_config.json', 'ta_guard.ps1', 'ta_probe.ps1', 'ta_daemon.ps1')

function Say([string]$s) { Write-Host ((Get-Date).ToString('HH:mm:ss') + ' ' + $s) }
function Stop2([string]$stage, [string]$msg, [int]$code) {
  Say ('RESULT=FAIL stage=' + $stage + ' detail=' + $msg + ' exit=' + $code)
  exit $code
}

# ---- 1 locate mount root -------------------------------------------------
$cands = New-Object System.Collections.ArrayList
if ($MountRoot) { [void]$cands.Add($MountRoot) }
[void]$cands.Add('C:\' + $script:cnDir)
[void]$cands.Add('W:\')
[void]$cands.Add('D:\' + $script:cnDir)
[void]$cands.Add('E:\' + $script:cnDir)

$srcDir = ''
foreach ($c in $cands) {
  $probe = Join-Path (Join-Path $c $SrcSub) 'ta_guard.ps1'
  if ([System.IO.File]::Exists($probe)) { $srcDir = (Join-Path $c $SrcSub); $MountRoot = $c; break }
}
if (-not $srcDir) { Stop2 'locate' 'no mount exposes a deploy dir' 1 }
Say ('MOUNT=' + $MountRoot + ' SRC=' + $srcDir)

# ---- 2 validate source before touching anything --------------------------
$bad = 0
foreach ($f in $script:files) {
  $p = Join-Path $srcDir $f
  if (-not [System.IO.File]::Exists($p)) { Say ('SRC_MISSING ' + $f); $bad++; continue }
  if ($f -like '*.json') {
    try { Get-Content -LiteralPath $p -Raw -Encoding UTF8 | ConvertFrom-Json | Out-Null; Say ('SRC_OK ' + $f) }
    catch { Say ('SRC_JSON_BAD ' + $f); $bad++ }
  } else {
    $errs = $null
    try { [void][System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$null, [ref]$errs) } catch { $errs = @('parser threw') }
    if ($errs -and $errs.Count -gt 0) { Say ('SRC_PARSE_BAD ' + $f + ' errs=' + $errs.Count); $bad++ }
    else { Say ('SRC_OK ' + $f) }
  }
}
if ($bad -gt 0) { Stop2 'validate' 'source files unusable, live copy untouched' 2 }

# ---- 3 ops root + replace changed files ---------------------------------
if (-not $OpsRoot) {
  if ([System.IO.Directory]::Exists('C:\ops\trae_agent')) { $OpsRoot = 'C:\ops\trae_agent' }
  elseif ([System.IO.Directory]::Exists('E:\ops\trae_agent')) { $OpsRoot = 'E:\ops\trae_agent' }
  else { $OpsRoot = 'C:\ops\trae_agent' }
}
if (-not $script:dry) {
  foreach ($d in @($OpsRoot, (Join-Path $OpsRoot 'state'), (Join-Path $OpsRoot 'exchange'), (Join-Path $OpsRoot 'logs'))) {
    if (-not [System.IO.Directory]::Exists($d)) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
  }
}
$ts = (Get-Date).ToString('yyyyMMddHHmmss')
$copied = 0
$same = 0
foreach ($f in $script:files) {
  $src = Join-Path $srcDir $f
  $dst = Join-Path $OpsRoot $f
  $srcLen = (Get-Item -LiteralPath $src).Length
  $dstLen = -1
  if ([System.IO.File]::Exists($dst)) { $dstLen = (Get-Item -LiteralPath $dst).Length }
  if ($dstLen -eq $srcLen) {
    $h1 = (Get-FileHash -LiteralPath $src -Algorithm SHA256).Hash
    $h2 = (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash
    if ($h1 -eq $h2) { Say ('SAME ' + $f); $same++; continue }
  }
  if ($script:dry) { Say ('WOULD_COPY ' + $f + ' local=' + $dstLen + ' src=' + $srcLen); continue }
  $try = 0
  while ($try -lt 3) {
    try {
      if ([System.IO.File]::Exists($dst)) { Copy-Item -LiteralPath $dst -Destination ($dst + '.bak-' + $ts) -Force }
      Copy-Item -LiteralPath $src -Destination $dst -Force
      Say ('COPIED ' + $f + ' from=' + $dstLen + ' to=' + $srcLen); $copied++; break
    } catch {
      $try++
      Say ('COPY_RETRY ' + $f + ' n=' + $try)
      Start-Sleep -Seconds 3
      if ($try -ge 3) { Stop2 'copy' ('cannot replace ' + $f) 3 }
    }
  }
}
Say ('COPY_SUMMARY copied=' + $copied + ' same=' + $same + ' ops=' + $OpsRoot)

# ---- 4 schedule ---------------------------------------------------------
$guardPs = Join-Path $OpsRoot 'ta_guard.ps1'
$daemonPs = Join-Path $OpsRoot 'ta_daemon.ps1'
$cfgPs = Join-Path $OpsRoot 'ta_config.json'
$taskArgs = '-NoProfile -ExecutionPolicy Bypass -File "' + $daemonPs + '" -ConfigPath "' + $cfgPs + '"'
$cur = $null
try { $cur = (Get-ScheduledTask -TaskName 'tra_agent_daemon' -ErrorAction Stop) } catch { $cur = $null }
$needReg = $true
if ($cur) {
  # Compare on a normalized form: an existing task may quote its paths or not, and we must not
  # re-register just because the spelling differs.
  $act = @($cur.Actions)[0]
  $exe = [string]$act.Execute
  if (-not $exe) { $exe = [string]$act.Command }
  $n1 = ($exe + ' ' + ([string]$act.Arguments)) -replace '"', '' -replace '\s+', ' '
  $n2 = ('powershell.exe ' + $taskArgs) -replace '"', '' -replace '\s+', ' '
  if ($n1.Trim().ToLower() -eq $n2.Trim().ToLower()) { $needReg = $false }
}
if ($script:dry) { Say ('WOULD_REGISTER_TASK need=' + $needReg) }
else {
  if ($needReg) {
    try { Stop-ScheduledTask -TaskName 'tra_agent_daemon' -ErrorAction SilentlyContinue } catch { }
    $tr = 'powershell.exe ' + $taskArgs
    & schtasks /create /tn tra_agent_daemon /tr $tr /sc minute /mo $IntervalMinutes /ru SYSTEM /f 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop2 'task' ('schtasks rc=' + $LASTEXITCODE) 4 }
    Say ('TASK_REGISTERED every=' + $IntervalMinutes + 'm')
  } else { Say 'TASK_OK unchanged' }
  # A round must never freeze the 5-minute cadence for days: the scheduled-task default is PT72H and
  # MultipleInstances=IgnoreNew then silently drops every trigger while one hung instance lives.
  # Normal round is ~3 min, so cap a single round at 20 minutes.
  try {
    $st = Get-ScheduledTask -TaskName 'tra_agent_daemon' -ErrorAction Stop
    # ExecutionTimeLimit is an ISO-8601 string in the task model ('PT72H' by default); a TimeSpan
    # round-trip serializes as '00:20:00' and Set-ScheduledTask then rejects the whole document.
    $lim = [string]$st.Settings.ExecutionTimeLimit
    $okLim = $false
    if ($lim -match '^PT(?:(\d+)H)?(?:(\d+)M)?$') {
      $mins = 0
      if ($matches[1]) { $mins += ([int]$matches[1] * 60) }
      if ($matches[2]) { $mins += [int]$matches[2] }
      if (($mins -gt 0) -and ($mins -le 25)) { $okLim = $true }
    }
    if (-not $okLim) {
      $set = $st.Settings
      $set.ExecutionTimeLimit = 'PT20M'
      Set-ScheduledTask -TaskName 'tra_agent_daemon' -Settings $set | Out-Null
      Say ('TASK_TIMELIMIT=PT20M was=' + $lim)
    } else { Say ('TASK_TIMELIMIT ok=' + $lim) }
  } catch { Say ('TASK_TIMELIMIT_WARN ' + $_.Exception.Message) }
  try { Start-ScheduledTask -TaskName 'tra_agent_daemon'; Say 'TASK_STARTED' } catch { Say 'TASK_START_FAILED' }
}

# ---- 5 proof round ------------------------------------------------------
if ($script:dry) { Say 'PROOF_SKIPPED dryrun'; Say 'RESULT=OK dryrun'; exit 0 }
& powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode RemoteManifest -Side ECS -ConfigPath $cfgPs
$rc = $LASTEXITCODE
Say ('PROOF rc=' + $rc)
if ($rc -ne 0) { Stop2 'proof' ('RemoteManifest rc=' + $rc) 5 }
Say 'RESULT=OK repaired'
exit 0
