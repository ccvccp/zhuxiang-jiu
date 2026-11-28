# ta_bootstrap_ecs.ps1 -- CloudGround Guardian ECS bootstrap (V3.6)
# Target: any ECS box whose COMPUTERNAME is present in ta_config.json hosts.<COMPUTERNAME>.
# Built for the new North China 2 box (i-2zeffnv2z8lslm2pptxk) whose P: mount is the CN-named
# directory directly under C:\ (see $cnMount below) and whose ops root is C:\ops\trae_agent
# (single C: volume, no E:).
# Pure ASCII by design: PS 5.1 parses BOM-less UTF-8 as ANSI, so the Chinese mount root is built
# from code points instead of literal characters.
# Exit: 0 ok (WARN allowed) / 1 parity or parse failure / 3 task registration failure
#       4 source dir or mount not ready / 5 unknown host (COMPUTERNAME not in cfg.hosts)
param(
  [string]$SourceRoot = "",
  [string]$ConfigPath = "",
  [switch]$SkipTask
)

$ErrorActionPreference = 'Stop'
$script:stamp = (Get-Date).ToString('yyyyMMddHHmmss')
$script:lines = New-Object System.Collections.ArrayList
$script:opsRoot = ''
$script:report = New-Object System.Collections.ArrayList
$script:warns = New-Object System.Collections.ArrayList

function Say([string]$s) {
  $line = ((Get-Date).ToUniversalTime().ToString('HH:mm:ssZ') + ' ' + $s)
  Write-Host $line
  [void]$script:lines.Add($line)
}
function Warn([string]$s) {
  Say ('WARN ' + $s)
  [void]$script:warns.Add($s)
}
function Step([string]$name, [string]$value) {
  [void]$script:report.Add(@{ step = $name; value = $value })
}
function Finish([int]$code, [string]$result) {
  Say ('RESULT=' + $result + ' exit=' + $code)
  $dir = $env:TEMP
  if ($script:opsRoot) {
    $cand = Join-Path $script:opsRoot 'reports'
    try { New-Item -ItemType Directory -Force -Path $cand | Out-Null; $dir = $cand } catch { $dir = $env:TEMP }
  }
  $logPath = Join-Path $dir ('bootstrap-' + $script:stamp + '.log')
  $jsonPath = Join-Path $dir ('bootstrap-' + $script:stamp + '.json')
  try { Set-Content -LiteralPath $logPath -Value ($script:lines -join "`r`n") -Encoding UTF8 } catch { }
  try {
    $obj = @{
      ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
      host = [string]$env:COMPUTERNAME
      result = $result
      exit_code = $code
      source = $SourceRoot
      ops_root = $script:opsRoot
      warns = @($script:warns)
      steps = @($script:report)
    }
    Set-Content -LiteralPath $jsonPath -Value ($obj | ConvertTo-Json -Depth 6) -Encoding UTF8
  } catch { }
  Say ('REPORT log=' + $logPath + ' json=' + $jsonPath)
  exit $code
}

function GetSha256([string]$p) {
  $sha = [System.Security.Cryptography.SHA256]::Create()
  try {
    $bytes = [System.IO.File]::ReadAllBytes($p)
    return ([System.BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '')
  } finally { $sha.Dispose() }
}

Say ('TA-BOOTSTRAP start host=' + [string]$env:COMPUTERNAME + ' stamp=' + $script:stamp)

# ---- 1. resolve source dir (P: view) ----
$cnMount = 'C:\' + (-join (0x7F51, 0x7AD9, 0x67B6, 0x6784, 0x8BBE, 0x8BA1 | ForEach-Object { [char]$_ }))
if (-not $SourceRoot) {
  if ($env:TA_SOURCE_ROOT) { $SourceRoot = [string]$env:TA_SOURCE_ROOT }
  else { $SourceRoot = Join-Path $cnMount 'zhuxiang-jiu\deploy\trae_agent' }
}
Say ('SOURCE ' + $SourceRoot)
$names = @('ta_config.json', 'ta_guard.ps1', 'ta_probe.ps1', 'ta_daemon.ps1')
$missing = @()
foreach ($n in $names) {
  if (-not [System.IO.File]::Exists((Join-Path $SourceRoot $n))) { $missing += $n }
}
if ($missing.Count -gt 0) {
  Say ('MISSING ' + ($missing -join ','))
  Warn ('source_not_ready path=' + $SourceRoot)
  Say 'HINT mount the P: share first, e.g.:'
  Say ('  rclone mount <remote>:<pc-path> "' + $cnMount + '" --vfs-cache-mode writes --dir-cache-time 10s')
  Say ('  or pass -SourceRoot <dir> / set TA_SOURCE_ROOT')
  Step 'source_check' ('missing=' + ($missing -join ','))
  Finish 4 'SOURCE_NOT_READY'
}
Step 'source_check' 'ok'

# ---- 2. config + host identity ----
if (-not $ConfigPath) { $ConfigPath = Join-Path $SourceRoot 'ta_config.json' }
$cfg = ([System.IO.File]::ReadAllText($ConfigPath, [System.Text.Encoding]::UTF8)).TrimStart([char]0xFEFF) | ConvertFrom-Json
Say ('CONFIG version=' + [string]$cfg.version + ' path=' + $ConfigPath)
$hostName = [string]$env:COMPUTERNAME
$hostCfg = $null
if ($null -ne $cfg.hosts) { $hostCfg = $cfg.hosts.PSObject.Properties[$hostName] }
if ($null -eq $hostCfg -or $null -eq $hostCfg.Value) {
  Say ('HOST ' + $hostName + ' not found in cfg.hosts')
  Say 'Add this block to ta_config.json hosts and re-run:'
  Say ('  "' + $hostName + '": { "ecs_p_root": "' + ($cnMount -replace '\\', '\\') + '", "ecs_ops_root": "C:\\\\ops\\\\trae_agent" },')
  Step 'host_identity' 'unknown'
  Finish 5 'UNKNOWN_HOST'
}
$script:opsRoot = [string]$hostCfg.Value.ecs_ops_root
$pRoot = [string]$hostCfg.Value.ecs_p_root
if (-not $script:opsRoot) { Say 'HOST cfg missing ecs_ops_root'; Finish 5 'UNKNOWN_HOST' }
if (-not $pRoot) { Say 'HOST cfg missing ecs_p_root'; Finish 5 'UNKNOWN_HOST' }
Say ('HOST tag=' + $hostName + ' ecs_p_root=' + $pRoot + ' ecs_ops_root=' + $script:opsRoot)
Step 'host_identity' ('ops=' + $script:opsRoot + ' p_root=' + $pRoot)

# optional: cross-check the instance id via the metadata service (best effort, never blocks)
try {
  $meta = (Invoke-WebRequest -Uri 'http://100.100.100.200/latest/meta-data/instance-id' -TimeoutSec 3 -UseBasicParsing).Content.Trim()
  Say ('META instance_id=' + $meta)
  Step 'instance_id' $meta
} catch {
  Warn 'metadata_unreachable instance_id_unverified'
}

# ---- 3. ops tree ----
foreach ($d in @('', 'state', 'exchange', 'reports', 'quarantine')) {
  $p = $script:opsRoot
  if ($d) { $p = Join-Path $script:opsRoot $d }
  try { New-Item -ItemType Directory -Force -Path $p | Out-Null } catch { }
  if (-not [System.IO.Directory]::Exists($p)) { Say ('MKDIR_FAIL ' + $p); Finish 3 'OPS_DIR_FAIL' }
}
Say ('OPS-ROOT ready ' + $script:opsRoot)

# mount visibility (the probe channel check will record FAIL until the mount is up)
$syncDir = Join-Path $pRoot ([string]$cfg.sync_dir_name)
if ([System.IO.Directory]::Exists($syncDir)) {
  Say ('PCHANNEL ok ' + $syncDir)
  Step 'pchannel' 'ok'
} else {
  Warn ('pchannel_missing ' + $syncDir)
  Step 'pchannel' 'missing'
}

# ---- 4. copy four files with backup ----
$parityBad = @()
foreach ($n in $names) {
  $src = Join-Path $SourceRoot $n
  $dst = Join-Path $script:opsRoot $n
  if ([System.IO.File]::Exists($dst)) {
    $bak = $dst + '.bak-' + $script:stamp
    try { Copy-Item -LiteralPath $dst -Destination $bak -Force } catch { Warn ('backup_failed ' + $n) }
  }
  try { Copy-Item -LiteralPath $src -Destination $dst -Force } catch { Say ('COPY_FAIL ' + $n); Finish 1 'COPY_FAIL' }
  $h1 = GetSha256 $src
  $h2 = GetSha256 $dst
  $match = ($h1 -eq $h2)
  Say ('PARITY ' + $n + ' sha=' + $h1.Substring(0, 16) + ' match=' + $match)
  Step ('parity_' + $n) ($(if ($match) { 'match' } else { 'MISMATCH' }))
  if (-not $match) { $parityBad += $n }
}
if ($parityBad.Count -gt 0) { Finish 1 'PARITY_MISMATCH' }

# ---- 5. parse check (PS 5.1 tokenizer) ----
$parseBad = @()
foreach ($n in @('ta_guard.ps1', 'ta_probe.ps1', 'ta_daemon.ps1')) {
  $dst = Join-Path $script:opsRoot $n
  $tokens = $null
  $errs = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile($dst, [ref]$tokens, [ref]$errs)
  $cnt = 0
  if ($null -ne $errs) { $cnt = @($errs).Count }
  Say ('PARSE ' + $n + ' errors=' + $cnt)
  Step ('parse_' + $n) ([string]$cnt)
  if ($cnt -gt 0) { $parseBad += $n }
}
if ($parseBad.Count -gt 0) { Finish 1 'PARSE_FAIL' }

# ---- 6. functional smoke: probe dry-run (rc 0 ideal; 1 = real FAIL such as channel down) ----
$probePs = Join-Path $script:opsRoot 'ta_probe.ps1'
& powershell -NoProfile -ExecutionPolicy Bypass -File $probePs -ConfigPath $ConfigPath -DryRun
$probeRc = $LASTEXITCODE
Say ('PROBE rc=' + $probeRc)
Step 'probe_dryrun' ([string]$probeRc)
if ($probeRc -ne 0 -and $probeRc -ne 1) { Warn ('probe_unexpected_rc=' + $probeRc) }

# ---- 7. functional smoke: ack (expect 0) and ECS manifest refusal (expect 3) ----
$guardPs = Join-Path $script:opsRoot 'ta_guard.ps1'
& powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Ack -Side ECS -ConfigPath $ConfigPath
$ackRc = $LASTEXITCODE
Say ('ACK rc=' + $ackRc)
Step 'ack' ([string]$ackRc)
if ($ackRc -ne 0) { Warn ('ack_rc=' + $ackRc) }
& powershell -NoProfile -ExecutionPolicy Bypass -File $guardPs -Mode Manifest -Side ECS -ConfigPath $ConfigPath
$refRc = $LASTEXITCODE
Say ('MANIFEST-REFUSE rc=' + $refRc + ' (expect 3)')
Step 'manifest_refuse' ([string]$refRc)
if ($refRc -ne 3) { Warn ('manifest_refuse_rc=' + $refRc) }

# ---- 8. rclone availability (RemoteManifest depends on it; missing => rc=2 fail-closed) ----
$rcExe = ''
if ($null -ne $cfg.sync_remote -and $cfg.sync_remote.rclone_path) { $rcExe = [string]$cfg.sync_remote.rclone_path }
if (-not $rcExe -or -not [System.IO.File]::Exists($rcExe)) {
  $cmd = Get-Command rclone -ErrorAction SilentlyContinue
  if ($null -ne $cmd) { $rcExe = [string]$cmd.Source }
  elseif ([System.IO.File]::Exists('C:\mnt\rclone\rclone.exe')) { $rcExe = 'C:\mnt\rclone\rclone.exe' }
  else { $rcExe = '' }
}
if ($rcExe) {
  Say ('RCLONE ' + $rcExe)
  Step 'rclone' $rcExe
} else {
  Warn 'rclone_missing RemoteManifest_will_fail_closed'
  Step 'rclone' 'missing'
}

# ---- 9. scheduled task (every 5 minutes, SYSTEM) ----
$taskName = 'tra_agent_daemon'
$daemonPs = Join-Path $script:opsRoot 'ta_daemon.ps1'
if ($SkipTask) {
  Say 'TASK skipped (-SkipTask)'
  Step 'task' 'skipped'
} else {
  $tr = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + $daemonPs + '"'
  & schtasks.exe /Create /TN $taskName /TR $tr /SC MINUTE /MO 5 /RU SYSTEM /RL HIGHEST /F | Out-Null
  $taskRc = $LASTEXITCODE
  Say ('TASK create rc=' + $taskRc + ' name=' + $taskName)
  Step 'task' ([string]$taskRc)
  if ($taskRc -ne 0) { Finish 3 'TASK_FAIL' }
  & schtasks.exe /Query /TN $taskName /FO LIST | Out-Null
  if ($LASTEXITCODE -ne 0) { Finish 3 'TASK_QUERY_FAIL' }
  Say 'TASK query ok'
}

Finish 0 'OK'
