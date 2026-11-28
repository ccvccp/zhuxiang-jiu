# ta_guard.ps1 -- CloudGround Guardian consistency tool (V3.12)
# Modes: Manifest / RemoteManifest / Diff / Rules / Verify / Canary / Ack / Fleet. Pure ASCII. PS 5.1.
# Copy-only quarantine: never deletes or moves originals; no file deletion on P: (iron rule 3: rclone only).
param(
  [ValidateSet('Manifest','RemoteManifest','Diff','Rules','Verify','Canary','Ack','Fleet')]
  [string]$Mode = 'Manifest',
  [ValidateSet('PC','ECS')]
  [string]$Side = 'PC',
  [string]$ConfigPath = "",
  [int]$TimeoutSec = 0
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot 'ta_config.json' }

function NowUtc { return (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') }
function ReadText([string]$p) {
  # Get-Content (both -Path and -LiteralPath) throws PathNotFound on the rclone/WinFsp mount even for
  # existing files; .NET IO reads the same paths fine. BOM from Set-Content -Encoding UTF8 is stripped
  # so ConvertFrom-Json parses the first token.
  $t = [System.IO.File]::ReadAllText($p, [System.Text.Encoding]::UTF8)
  return $t.TrimStart([char]0xFEFF)
}
function LoadConfig([string]$p) {
  return ((ReadText $p) | ConvertFrom-Json)
}
# Dual-host config (V3.5): hosts.<COMPUTERNAME> overrides the top-level defaults. The top-level
# ecs_p_root / ecs_ops_root deliberately stay at the OLD-box values, so any reader that has not been
# migrated still resolves exactly what it did before (zero behaviour change, fail-safe).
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
function GetSideRoot($cfg, [string]$side) {
  if ($side -eq 'PC') { return [string]$cfg.pc_root } else { return (GetEcsPRoot $cfg) }
}
function GetSyncDir($cfg, [string]$side) {
  return (Join-Path (GetSideRoot $cfg $side) ([string]$cfg.sync_dir_name))
}
# Dual-host naming (V3.6): artifacts written into the shared dir carry the writer's COMPUTERNAME, so
# two ECS boxes can run the daemon concurrently without overwriting each other's manifest or
# answering each other's canary. manifest-pc.json stays unsuffixed (the PC is the single producer).
function GetHostTag { return [string]$env:COMPUTERNAME }
function GetEcsManifestName { return ('manifest-ecs-' + (GetHostTag) + '.json') }

# ---- E4: ECS-side shared-dir write channel (local spool + rclone remote-direct publish) ----
# The mount is --read-only: Set-Content/New-Item against it fail, which silently lost every Diff
# report, Verify quarantine and Ack after the 2026-11-19 mount redesign. ECS-side artifacts are
# now written to the local ops volume first, then published with rclone copyto/copy --inplace
# (remote-direct, never through the mount; same pattern as RemoteManifest/Fleet). A publish
# failure keeps the local copy and only warns -- mode exit-code semantics are unchanged.
function GetRcloneExe($cfg) {
  $rcExe = ''
  if ($null -ne $cfg.sync_remote -and $cfg.sync_remote.rclone_path) { $rcExe = [string]$cfg.sync_remote.rclone_path }
  if ($rcExe -and -not (Test-Path -LiteralPath $rcExe)) { $rcExe = '' }
  if (-not $rcExe) {
    $rcCmd = Get-Command rclone -ErrorAction SilentlyContinue
    if ($null -ne $rcCmd) { $rcExe = [string]$rcCmd.Source }
  }
  if (-not $rcExe -and (Test-Path -LiteralPath 'C:\mnt\rclone\rclone.exe')) { $rcExe = 'C:\mnt\rclone\rclone.exe' }
  return $rcExe
}
function GetRemoteSyncDir($cfg) {
  $rr = ''
  if ($null -ne $cfg.sync_remote -and [string]$cfg.sync_remote.remote_root) { $rr = [string]$cfg.sync_remote.remote_root }
  if (-not $rr) { return '' }
  return ($rr.TrimEnd('/') + '/' + [string]$cfg.sync_dir_name)
}
function PublishFile($cfg, [string]$localFile, [string]$relName) {
  # relName: '/'-separated path relative to the shared dir. Returns $true on rc=0.
  $rcExe = GetRcloneExe $cfg
  $remoteDir = GetRemoteSyncDir $cfg
  if (-not $rcExe -or -not $remoteDir) { return $false }
  $out = $remoteDir + '/' + $relName
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & $rcExe copyto $localFile $out --inplace --timeout 60s --contimeout 10s --retries 2 --low-level-retries 5 2>&1 | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch { return $false } finally { $ErrorActionPreference = $prevEap }
}
function PublishTree($cfg, [string]$localDir, [string]$relName) {
  $rcExe = GetRcloneExe $cfg
  $remoteDir = GetRemoteSyncDir $cfg
  if (-not $rcExe -or -not $remoteDir) { return $false }
  $out = $remoteDir + '/' + $relName
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & $rcExe copy $localDir $out --inplace --timeout 60s --contimeout 10s --retries 2 --low-level-retries 5 2>&1 | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch { return $false } finally { $ErrorActionPreference = $prevEap }
}

$cfg = LoadConfig $ConfigPath
$root = GetSideRoot $cfg $Side
$syncDir = GetSyncDir $cfg $Side
if ($TimeoutSec -le 0) { $TimeoutSec = [int]$cfg.sync.canary_timeout_sec }

# ---------------- Manifest ----------------
if ($Mode -eq 'Manifest') {
  # Iron rule 2: Get-ChildItem -Recurse on the P: mount (C:\mnt\pcweb) hangs. ECS view MUST use RemoteManifest.
  if ($Side -eq 'ECS') {
    Write-Host 'TA-MANIFEST status=REFUSED detail=ecs_manifest_forbidden use=RemoteManifest exit=3'
    exit 3
  }
  if (-not (Test-Path -LiteralPath $syncDir)) { New-Item -ItemType Directory -Force -Path $syncDir | Out-Null }
  $exclude = @{}
  foreach ($d in @($cfg.guard.exclude_dirs)) { $exclude[[string]$d.ToLower()] = $true }
  $exts = @{}
  foreach ($e in @($cfg.guard.scan_ext)) { $exts[[string]$e.ToLower()] = $true }
  $files = New-Object System.Collections.ArrayList
  $maxFiles = [int]$cfg.guard.max_files
  $maxBytes = [long]$cfg.guard.max_file_bytes
  $rootLen = $root.Length
  # -Force: files/dirs carrying the Hidden attribute are still part of this tree and are mirrored to
  # every ECS box, so omitting them made Diff report them as ECS_ONLY on every single round (measured
  # 2026-11-28: 1199 permanent false positives, 950 under zhuxiang-jiu/backend).
  Get-ChildItem -LiteralPath $root -Recurse -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
    if ($files.Count -ge $maxFiles) { return }
    $f = $_
    $rel = $f.FullName.Substring($rootLen).TrimStart('\')
    $segs = $rel -split '\\'
    $skip = $false
    for ($i = 0; $i -lt ($segs.Length - 1); $i++) {
      if ($exclude.ContainsKey($segs[$i].ToLower())) { $skip = $true; break }
    }
    if ($skip) { return }
    if (-not $exts.ContainsKey($f.Extension.ToLower())) { return }
    if ($f.Length -gt $maxBytes) { return }
    try {
      $h = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash
      # md5 is kept ONLY as a Diff fallback for SFTP remotes that expose no sha256 (security-hard-coded I.6 exemption:
      # consistency comparison, never a security use).
      $m = (Get-FileHash -LiteralPath $f.FullName -Algorithm MD5).Hash
      [void]$files.Add(@{ rel = $rel; size = $f.Length; mtime = $f.LastWriteTimeUtc.Ticks; sha = $h; md5 = $m; source = 'local' })
    } catch { }
  }
  $manifest = @{ side = $Side; ts = (NowUtc); root = $root; files = @($files) }
  $json = $manifest | ConvertTo-Json -Depth 5
  $out = Join-Path $syncDir ('manifest-' + $Side.ToLower() + '.json')
  Set-Content -LiteralPath $out -Value $json -Encoding UTF8
  Write-Host ("TA-MANIFEST side={0} files={1} out={2}" -f $Side, $files.Count, $out)
  exit 0
}

# ---------------- RemoteManifest (ECS side: PC view via rclone remote-direct enumeration, NEVER the mount) ----------------
# Iron rule 2: enumerating C:\mnt\pcweb hangs, so the ECS view is built from `rclone lsjson <remote>` (SFTP, no mount).
# Hash degrade chain for Diff is reason for the md5 field (security-hard-coded I.6 exemption: consistency only).
if ($Mode -eq 'RemoteManifest') {
  if ($Side -ne 'ECS') {
    Write-Host 'TA-REMOTE-MANIFEST status=REFUSED detail=ecs_side_only exit=3'
    exit 3
  }
  $remoteRoot = ''
  $rcTimeout = 120
  if ($null -ne $cfg.sync_remote) {
    if ([string]$cfg.sync_remote.remote_root) { $remoteRoot = [string]$cfg.sync_remote.remote_root }
    if ($null -ne $cfg.sync_remote.timeout_sec) { $rcTimeout = [int]$cfg.sync_remote.timeout_sec }
  }
  # Fail closed instead of falling back to a hard-coded path: this literal used to be the CJK remote path,
  # and a BOM-less .ps1 is decoded as ANSI by PowerShell 5.1, which silently garbles it.
  if (-not $remoteRoot) { Write-Host 'TA-REMOTE-MANIFEST status=REFUSED detail=remote_root_missing exit=3'; exit 3 }
  # rclone is often installed for the mount only and absent from PATH; resolve config -> PATH -> known mount dir.
  $rcExe = ''
  if ($null -ne $cfg.sync_remote -and $cfg.sync_remote.rclone_path) { $rcExe = [string]$cfg.sync_remote.rclone_path }
  if ($rcExe -and -not (Test-Path -LiteralPath $rcExe)) { $rcExe = '' }
  if (-not $rcExe) {
    $rcCmd = Get-Command rclone -ErrorAction SilentlyContinue
    if ($null -ne $rcCmd) { $rcExe = [string]$rcCmd.Source }
  }
  if (-not $rcExe -and (Test-Path -LiteralPath 'C:\mnt\rclone\rclone.exe')) { $rcExe = 'C:\mnt\rclone\rclone.exe' }
  if (-not $rcExe) {
    Write-Host 'TA-REMOTE-MANIFEST status=INDETERMINATE detail=rclone_missing fail_closed'
    exit 2
  }
  # No '--hash': the SFTP backend returns no hashes (measured sha256=0 md5=0), the flag only adds
  # per-object work on a latency-bound link. Byte-level SHA256 comes from the ecs_hash block below.
  # The SFTP path rides a reverse tunnel that flaps (observed "actively refused" / "handshake failed:
  # EOF" every few minutes), so one transient refusal must not kill the round: retry with backoff and
  # keep the SSH channel count low so enumeration cannot starve the mount that ecs_hash reads through.
  $rcArgs = @('lsjson', $remoteRoot, '--recursive', '--files-only',
              '--timeout', ([string]$rcTimeout + 's'), '--contimeout', '10s',
              '--retries', '3', '--low-level-retries', '20',
              '--sftp-concurrency', '2', '--checkers', '2', '--transfers', '1')
  # Directory pruning MUST use a trailing-slash filter rule (V3.11): measured 2026-11-18 on this tree,
  # "--exclude '**/<dir>/**'" did NOT prune - the recursive walk still emitted 912 .git entries and
  # descended into node_modules - while "--filter '- <dir>/'" pruned at the directory itself
  # (.git hits dropped to 0). Pruning is what keeps the walk affordable: lsjson is a single-goroutine
  # per-directory serial walk, so cost = directory count x RTT (~66-75 files/s measured).
  foreach ($d in @($cfg.guard.exclude_dirs)) { $rcArgs += @('--filter', ('- ' + [string]$d + '/')) }
  # Hard wall-clock cap (V3.11): rclone --timeout is an IO-idle timer and does NOT fire when the reverse
  # tunnel is half-open (TCP accepted, peer gone) - the process then blocks in a socket read forever.
  # Measured 2026-11-18: one lsjson sat >10 min at 1.3s CPU and froze the daemon round; with
  # MultipleInstances=IgnoreNew every later 5-minute trigger was dropped, so the whole agent stalled
  # silently for as long as the hung process lived. Run the child process and kill it on timeout;
  # rc=124 is reported as enumFailed, which reuses the previous manifest instead of corrupting state.
  # UTF-8 is pinned on the redirected streams (PS 5.1 under SYSTEM has no console and would decode
  # rclone's UTF-8 output as OEM/GBK, turning Chinese paths into mojibake).
  # Budget sizing (V3.11): the cap must exceed a *healthy* walk, otherwise every round falls back and the
  # manifest never refreshes -> Fleet reports every node stale. Measured on this tree: unpruned full walk
  # did not finish in 420s (27750 entries emitted, still running); pruned walk reached 17887 entries at
  # 240s. A healthy pruned round therefore needs ~360-480s, so allow 4x the idle timeout with a 600s
  # floor; the cap only fires on a wedged tunnel, where waiting longer buys nothing.
  $hardSec = [Math]::Max($rcTimeout * 4, 600)
  $argLine = (($rcArgs | ForEach-Object { $a = [string]$_; if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a } }) -join ' ')
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $rcExe
  $psi.Arguments = $argLine
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
  $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
  $rawText = ''
  $errText = ''
  $rc = 1
  $timedOut = $false
  $proc = $null
  try {
    $proc = [System.Diagnostics.Process]::Start($psi)
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    if (-not $proc.WaitForExit($hardSec * 1000)) {
      $timedOut = $true
      try { $proc.Kill() } catch { }
    }
    try { $rawText = [string]$outTask.GetAwaiter().GetResult() } catch { }
    try { $errText = [string]$errTask.GetAwaiter().GetResult() } catch { }
    if ($timedOut) { $rc = 124 } else { $rc = [int]$proc.ExitCode }
  } catch {
    $rc = 1
    $errText = [string]$_.Exception.Message
  } finally {
    if ($null -ne $proc) { try { $proc.Dispose() } catch { } }
  }
  if ($timedOut) { Write-Host ("TA-REMOTE-MANIFEST warn=rclone_hard_timeout sec={0} remote={1}" -f $hardSec, $remoteRoot) }
  $rawLines = @()
  if ($rawText) { $rawLines = @($rawText -split "`r?`n" | Where-Object { $_ -ne '' }) }
  $enumFailed = ($rc -ne 0)
  if ($enumFailed) {
    Write-Host ("TA-REMOTE-MANIFEST warn=rclone_rc_{0} remote={1} fallback=previous_manifest" -f $rc, $remoteRoot)
    if ($errText) { Write-Host ("TA-REMOTE-MANIFEST warn=rclone_err={0}" -f (($errText -split "`r?`n" | Where-Object { $_ } | Select-Object -First 1) -replace '\s+', ' ')) }
  }
  # fail-visible: undecodable bytes surface as U+FFFD; report instead of silently dropping entries.
  $badLines = @($rawLines | Where-Object { $_ -and $_.IndexOf([char]0xFFFD) -ge 0 }).Count
  if ($badLines -gt 0) { Write-Host ("TA-REMOTE-MANIFEST warn=path_encoding_suspect lines={0}" -f $badLines) }
  $items = @()
  if (-not $enumFailed) {
    try {
      # PS 5.1 gotcha: ConvertFrom-Json emits a JSON array as ONE object, so @(<pipeline>) would wrap the
      # entire array into a single element and every $it.Path/$it.Size would then read a whole column.
      # Assign first (unwraps to Object[]), then wrap with @() to get the real element list.
      $parsed = ($rawLines -join "`n") | ConvertFrom-Json
      if ($null -ne $parsed) { $items = @($parsed) }
    } catch {
      Write-Host 'TA-REMOTE-MANIFEST status=INDETERMINATE detail=lsjson_unparsable fail_closed'
      exit 2
    }
  }
  $exclude = @{}
  foreach ($d in @($cfg.guard.exclude_dirs)) { $exclude[[string]$d.ToLower()] = $true }
  $exts = @{}
  foreach ($e in @($cfg.guard.scan_ext)) { $exts[[string]$e.ToLower()] = $true }
  $maxFiles = [int]$cfg.guard.max_files
  $maxBytes = [long]$cfg.guard.max_file_bytes
  $files = New-Object System.Collections.ArrayList
  $truncated = $false
  foreach ($it in $items) {
    if ($files.Count -ge $maxFiles) { $truncated = $true; break }
    $rel = ([string]$it.Path).Replace('\', '/').TrimStart('/')
    if (-not $rel) { continue }
    if (-not $exts.ContainsKey([System.IO.Path]::GetExtension($rel).ToLower())) { continue }
    $segs = $rel -split '/'
    $skip = $false
    for ($i = 0; $i -lt ($segs.Length - 1); $i++) {
      if ($exclude.ContainsKey($segs[$i].ToLower())) { $skip = $true; break }
    }
    if ($skip) { continue }
    $size = [long]$it.Size
    if ($size -gt $maxBytes) { continue }
    $sha = ''
    $md5 = ''
    if ($null -ne $it.Hashes) {
      foreach ($prop in $it.Hashes.PSObject.Properties) {
        $kn = ([string]$prop.Name).ToUpper().Replace('-', '')
        if ($kn -eq 'SHA256') { $sha = ([string]$prop.Value).ToUpper() }
        elseif ($kn -eq 'MD5') { $md5 = ([string]$prop.Value).ToUpper() }
      }
    }
    $ticks = 0
    try {
      $mt = [regex]::Replace([string]$it.ModTime, '(\.\d{7})\d+', '$1')
      $ticks = ([datetimeoffset]::Parse($mt)).UtcDateTime.Ticks
    } catch { $ticks = 0 }
    [void]$files.Add(@{ rel = $rel; size = $size; mtime = $ticks; sha = $sha; md5 = $md5; source = ('rclone:' + $remoteRoot) })
  }

  # Degraded mode: the enumeration failed (tunnel refused / handshake EOF). The byte-level hashing below
  # reads through the mount and does not need a fresh file list, so reuse the last published manifest
  # instead of dropping the whole round. The result is explicitly marked stale and is NOT pushed to the
  # shared dir, so a stale file set can never masquerade as a fresh enumeration for the PC/ECS diff.
  $staleEnum = $false
  if ($enumFailed) {
    $opsRootP = GetOpsRoot $cfg
    if (-not $opsRootP) { $opsRootP = 'E:\ops\trae_agent' }
    $prevMf = Join-Path (Join-Path $opsRootP 'exchange') (GetEcsManifestName)
    if ([System.IO.File]::Exists($prevMf)) {
      try {
        $pm = (ReadText $prevMf) | ConvertFrom-Json
        foreach ($pc in @($pm.files)) {
          if ($null -eq $pc -or -not ([string]$pc.rel)) { continue }
          [void]$files.Add(@{ rel = [string]$pc.rel; size = [long]$pc.size; mtime = [long]$pc.mtime; sha = [string]$pc.sha; md5 = [string]$pc.md5; source = ('stale:' + $remoteRoot) })
        }
      } catch { }
    }
    if ($files.Count -eq 0) {
      Write-Host ("TA-REMOTE-MANIFEST status=INDETERMINATE detail=rclone_rc_{0}_no_previous_manifest remote={1} fail_closed" -f $rc, $remoteRoot)
      exit 2
    }
    $staleEnum = $true
    Write-Host ("TA-REMOTE-MANIFEST status=STALE detail=rclone_rc_{0} reuse_files={1}" -f $rc, $files.Count)
  }

  # ---- ECS-side byte-level hashing (V3.7) ----
  # `rclone lsjson --hash` against the SFTP backend returns no hashes at all (measured sha256=0 md5=0),
  # which is why Diff could only ever report SIZE_ONLY = unverified. So the bytes are actually read here
  # from the rclone/WinFsp mount and SHA256 is computed locally. .NET IO is the only reader proven to
  # work on that mount (Get-Content / Get-FileHash hang or claim the file is missing).
  # Cost control: a persistent cache keyed by rel+size+mtime skips unchanged files, and each run is
  # bounded (file count / byte count / wall clock) so the 5-minute daemon is never dragged down. The
  # cache fills across runs until coverage is complete. A read whose length disagrees with the lsjson
  # size is a torn read: no sha is claimed for it and nothing is cached.
  # Enumeration shrink gate (V3.12): a wrong or empty root still enumerates with rc=0, and that round
  # would both publish a bogus manifest (fabricating pc_only / ecs_only drift) and prune the whole
  # hash cache. Compare against the last published count and refuse instead.
  $enumRefused = $false
  $enumRatio = 0.5
  $enumMin = 200
  if ($null -ne $cfg.guard) {
    if ($null -ne $cfg.guard.enum_shrink_ratio) { $enumRatio = [double]$cfg.guard.enum_shrink_ratio }
    if ($null -ne $cfg.guard.enum_shrink_min_files) { $enumMin = [int]$cfg.guard.enum_shrink_min_files }
  }
  $hzEnabled = $true
  $hzFiles = 1500
  $hzBytes = [long]536870912
  $hzSec = 120
  $hzCacheName = 'ecs-hash-cache.json'
  if ($null -ne $cfg.ecs_hash) {
    if ($null -ne $cfg.ecs_hash.enabled) { $hzEnabled = [bool]$cfg.ecs_hash.enabled }
    if ($null -ne $cfg.ecs_hash.files_per_run) { $hzFiles = [int]$cfg.ecs_hash.files_per_run }
    if ($null -ne $cfg.ecs_hash.bytes_per_run) { $hzBytes = [long]$cfg.ecs_hash.bytes_per_run }
    if ($null -ne $cfg.ecs_hash.time_budget_sec) { $hzSec = [int]$cfg.ecs_hash.time_budget_sec }
    if ([string]$cfg.ecs_hash.cache_name) { $hzCacheName = [string]$cfg.ecs_hash.cache_name }
  }
  $hzReadSec = 30
  if (($null -ne $cfg.ecs_hash) -and ($null -ne $cfg.ecs_hash.read_timeout_sec)) { $hzReadSec = [int]$cfg.ecs_hash.read_timeout_sec }
  if ($hzReadSec -lt 5) { $hzReadSec = 5 }
  $hzFlushEvery = 100
  $hashed = 0; $hzCached = 0; $hzFail = 0; $hzPending = 0; $hzHung = 0; $hzBytesDone = [long]0
  # First failure reason, published inside the manifest: without it a remote reader cannot tell a
  # broken mount from an old toolchain (both used to show up as sha=0 and nothing else).
  $hzFirstErr = ''
  # opsRoot is resolved here as well: it is normally computed further down for the manifest publish,
  # and the hash cache must live on the local disk (E:) rather than inside the enumerating remote root.
  $hzOpsRoot = GetOpsRoot $cfg
  if (-not $hzOpsRoot) { $hzOpsRoot = 'E:\ops\trae_agent' }
  $hzStateDir = Join-Path $hzOpsRoot 'state'
  if (-not [System.IO.Directory]::Exists($hzStateDir)) { [System.IO.Directory]::CreateDirectory($hzStateDir) | Out-Null }
  $hzCachePath = Join-Path $hzStateDir $hzCacheName
  if ($hzEnabled) {
    $hzMap = @{}
    if ([System.IO.File]::Exists($hzCachePath)) {
      try {
        $hzOld = ((ReadText $hzCachePath) | ConvertFrom-Json)
        foreach ($e in @($hzOld.files)) { if ([string]$e.rel) { $hzMap[[string]$e.rel] = $e } }
      } catch { $hzMap = @{} }
    }
    $hzNew = New-Object System.Collections.ArrayList
    $hzEcsRoot = GetEcsPRoot $cfg
    $hzSw = [System.Diagnostics.Stopwatch]::StartNew()
    # Atomic publish of the cache, callable mid-run: a round that dies on a hung mount must not lose the
    # files it already proved. PID-suffixed temp name: a manual run can overlap the 5-minute daemon, and a
    # shared .tmp would let one process publish the other's half-written file.
    $hzSave = {
      param([bool]$prune = $false)
      try {
        $hzTmp = $hzCachePath + '.' + $PID + '.tmp'
        # A mid-run flush only holds the entries visited so far, so it must carry the untouched old
        # entries forward or an aborted round would shrink coverage. Only the end-of-round publish
        # prunes, because by then every current file has been visited (cache/read/skip).
        $hzOut = @($hzNew)
        if (-not $prune) {
          $hzSeen = @{}
          foreach ($e in $hzNew) { $hzSeen[[string]$e.rel] = $true }
          $hzOut = @($hzNew) + @($hzMap.Values | Where-Object { -not $hzSeen.ContainsKey([string]$_.rel) })
        }
        $hzJson = (@{ version = 1; ts = (NowUtc); files = @($hzOut) } | ConvertTo-Json -Depth 4)
        [System.IO.File]::WriteAllText($hzTmp, $hzJson, (New-Object System.Text.UTF8Encoding($false)))
        if ([System.IO.File]::Exists($hzCachePath)) {
          try { [System.IO.File]::Replace($hzTmp, $hzCachePath, $null) }
          catch { [System.IO.File]::Delete($hzCachePath); [System.IO.File]::Move($hzTmp, $hzCachePath) }
        } else { [System.IO.File]::Move($hzTmp, $hzCachePath) }
        return $true
      } catch { return $false }
    }
    $hzAbortAll = $false
    foreach ($f in $files) {
        $rel = [string]$f.rel
        $fmtime = [long]$f.mtime
        # mtime==0 means the lsjson timestamp did not parse; without it the cache cannot prove the
        # content is unchanged, so the entry is re-read instead of trusted.
        if (($fmtime -gt 0) -and $hzMap.ContainsKey($rel)) {
          $c = $hzMap[$rel]
          if (([long]$c.size -eq [long]$f.size) -and ([long]$c.mtime -eq $fmtime) -and [string]$c.sha) {
            $f.sha = ([string]$c.sha).ToUpper()
            $hzCached++
            [void]$hzNew.Add(@{ rel = $rel; size = [long]$f.size; mtime = $fmtime; sha = ([string]$c.sha).ToUpper() })
            continue
          }
        }
        if ($hzAbortAll -or ($hashed -ge $hzFiles) -or ($hzBytesDone -ge $hzBytes) -or ($hzSw.Elapsed.TotalSeconds -ge $hzSec)) {
          $hzPending++
          # keep whatever the cache already proved, otherwise this run would shrink coverage
          if ($hzMap.ContainsKey($rel)) {
            $c2 = $hzMap[$rel]
            if (([long]$c2.size -eq [long]$f.size) -and ([long]$c2.mtime -eq $fmtime) -and [string]$c2.sha) {
              $f.sha = ([string]$c2.sha).ToUpper()
              [void]$hzNew.Add(@{ rel = $rel; size = [long]$f.size; mtime = $fmtime; sha = ([string]$c2.sha).ToUpper() })
            }
          }
          continue
        }
        $full = Join-Path $hzEcsRoot ($rel.Replace('/', '\'))
        try {
          if (-not [System.IO.File]::Exists($full)) {
            $hzFail++; if (-not $hzFirstErr) { $hzFirstErr = ('missing:' + $rel) }
            continue
          }
          # Bounded read. The WinFsp/SFTP stack can leave a read pending forever (observed: a whole round
          # sat >20 min inside ReadAllBytes at ~0% CPU). So read in 1 MiB chunks and give each chunk
          # $hzReadSec to complete; a chunk that misses the deadline is a hung mount, not a file error.
          # An aborted stream is deliberately NOT disposed: Dispose touches the same stuck handle and
          # blocks too, so the handle is left for the OS to reclaim at process exit.
          $hzFs = $null
          $hzAlgF = [System.Security.Cryptography.SHA256]::Create()
          $hzRead = [long]0
          $hzAbort = $false
          $hzErr = $false
          $hzErrMsg = ''
          $hzHash = $null
          try {
            $hzSz = [long]$f.size
            $hzCap = [int][Math]::Min([long]1048576, [Math]::Max([long]1, $hzSz))
            $hzChunk = New-Object byte[] $hzCap
            $hzFs = New-Object System.IO.FileStream($full, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
            while ($hzRead -lt $hzSz) {
              $want = [int][Math]::Min([long]$hzChunk.Length, ($hzSz - $hzRead))
              $task = $hzFs.ReadAsync($hzChunk, 0, $want)
              if (-not $task.Wait([int]($hzReadSec * 1000))) { $hzAbort = $true; break }
              $n = $task.Result
              if ($n -le 0) { break }
              [void]$hzAlgF.TransformBlock($hzChunk, 0, $n, $null, 0)
              $hzRead += $n
            }
            if (-not $hzAbort) {
              [void]$hzAlgF.TransformFinalBlock((New-Object byte[] 0), 0, 0)
              $hzHash = [System.BitConverter]::ToString($hzAlgF.Hash).Replace('-', '')
            }
          } catch {
            $hzErr = $true
            $hzErrMsg = ('{0}:{1}' -f $_.Exception.GetType().Name, $_.Exception.Message)
          }
          finally { $hzAlgF.Dispose() }
          if ($hzAbort) {
            $hzHung++; $hzFail++
            if (-not $hzFirstErr) { $hzFirstErr = ('hung:' + $rel) }
            # 3 hung files means the mount itself is gone: stop reading instead of stacking blocked threads.
            if ($hzHung -ge 3) { $hzAbortAll = $true }
            continue
          }
          if ($hzFs -ne $null) { try { $hzFs.Dispose() } catch { } }
          if ($hzErr -or (-not $hzHash)) {
            $hzFail++; if (-not $hzFirstErr) { $hzFirstErr = ('read:' + $rel + ':' + $hzErrMsg) }
            continue
          }
          if ($hzRead -ne [long]$f.size) {
            $hzFail++; if (-not $hzFirstErr) { $hzFirstErr = ('torn:' + $rel) }
            continue
          }
          $f.sha = $hzHash
          $hashed++
          $hzBytesDone += $hzRead
          [void]$hzNew.Add(@{ rel = $rel; size = [long]$f.size; mtime = $fmtime; sha = $hzHash })
          if (($hashed % $hzFlushEvery) -eq 0) { [void](& $hzSave) }
        } catch { $hzFail++; if (-not $hzFirstErr) { $hzFirstErr = ('io:' + $rel) } }
    }
    # Enumeration shrink gate (V3.12): rc=0 on a wrong root yields an empty list, and both the publish
    # below and the prune just after would then act on it - fabricating a full pc_only/ecs_only drift
    # report and wiping the coverage cache in a single round (observed 2026-11-18 with a test root).
    # Refuse the round instead: keep the previous shared manifest and the whole cache.
    $enumPrev = 0
    $enumPrevPath = Join-Path (Join-Path $hzOpsRoot 'exchange') (GetEcsManifestName)
    if ([System.IO.File]::Exists($enumPrevPath)) {
      try { $enumPrev = @(((ReadText $enumPrevPath) | ConvertFrom-Json).files).Count } catch { $enumPrev = 0 }
    }
    if ((-not $staleEnum) -and ($enumPrev -ge $enumMin) -and ($files.Count -lt [int][Math]::Floor($enumPrev * $enumRatio))) {
      $enumRefused = $true
      Write-Host ("TA-REMOTE-MANIFEST status=REFUSED detail=enum_shrink files={0} prev={1} min_prev={2} ratio={3} keep_cache=1" -f $files.Count, $enumPrev, $enumMin, $enumRatio)
    }
    # Final publish on the local E: volume (never P:): prune-by-rebuild keeps the cache bounded by the
    # current file set. Mid-run flushes already saved most of the work, so a crash only costs the tail.
    # A refused round must NOT prune: that would destroy the only coverage evidence it has.
    if (-not $enumRefused) {
      if (-not (& $hzSave $true)) { Write-Host 'TA-REMOTE-MANIFEST warn=hash_cache_write_failed' }
    }
  } else { $hzPending = $files.Count }

  if (-not (Test-Path -LiteralPath $syncDir)) { New-Item -ItemType Directory -Force -Path $syncDir | Out-Null }
  # hash telemetry travels with the manifest: a remote reader (Fleet) can then distinguish "mount not
  # readable" (fail >= files, err=read:/missing:/hung:) from "old toolchain" (no hash block at all) -
  # both used to look identical from the outside (sha=0 and nothing else).
  $hzBlock = @{ enabled = [int]$hzEnabled; hashed = $hashed; cached = $hzCached; pending = $hzPending; fail = $hzFail; hung = $hzHung; err = $hzFirstErr }
  $manifest = @{ side = 'ECS'; ts = (NowUtc); root = $remoteRoot; source = 'rclone'; stale = $staleEnum; truncated = $truncated; host = (GetHostTag); hash = $hzBlock; files = @($files) }
  # Iron rule 5: overwriting a multi-MB file through the mount corrupts it (observed: the 3MB
  # manifest-ecs.json ended up holding 3 concatenated JSON documents and Diff could not parse it).
  # So the authoritative copy goes to the ECS local disk (never P:), then rclone publishes it to the
  # shared dir by remote-direct write with --inplace.
  $opsRoot = GetOpsRoot $cfg
  if (-not $opsRoot) { $opsRoot = 'E:\ops\trae_agent' }
  $exDir = Join-Path $opsRoot 'exchange'
  if (-not (Test-Path -LiteralPath $exDir)) { New-Item -ItemType Directory -Force -Path $exDir | Out-Null }
  $mfName = GetEcsManifestName
  $localOut = Join-Path $exDir $mfName
  # A refused round keeps the previous local copy: it is the baseline the shrink gate compares against
  # on the next round, and Diff reads it as the authoritative ECS enumeration.
  if (-not $enumRefused) { Set-Content -LiteralPath $localOut -Value ($manifest | ConvertTo-Json -Depth 5) -Encoding UTF8 }
  $out = $remoteRoot.TrimEnd('/') + '/' + ([string]$cfg.sync_dir_name) + '/' + $mfName
  $prevEap2 = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $pubRc = 1
  if ($staleEnum -or $enumRefused) {
    # Never overwrite the shared manifest with a reused or suspiciously short file list: Diff treats
    # that file as the authoritative ECS enumeration and would fabricate pc_only / ecs_only rows.
    $pubRc = 0
    if ($staleEnum) { Write-Host 'TA-REMOTE-MANIFEST warn=publish_skipped_stale' }
    if ($enumRefused) { Write-Host 'TA-REMOTE-MANIFEST warn=publish_skipped_enum_refused' }
  } else {
    try {
      & $rcExe copyto $localOut $out --inplace 2>&1 | Out-Null
      $pubRc = $LASTEXITCODE
    } catch {
      $pubRc = 1
    } finally {
      $ErrorActionPreference = $prevEap2
    }
  }
  if ($pubRc -ne 0) {
    Write-Host ("TA-REMOTE-MANIFEST status=INDETERMINATE detail=manifest_publish_rc_{0} target={1} local={2} fail_closed" -f $pubRc, $out, $localOut)
    exit 2
  }
  $withSha = @($files | Where-Object { $_.sha }).Count
  $withMd5 = @($files | Where-Object { $_.md5 }).Count
  Write-Host ("TA-REMOTE-MANIFEST side=ECS files={0} sha256={1} md5={2} stale={3} truncated={4} out={5} local={6}" -f $files.Count, $withSha, $withMd5, $staleEnum, $truncated, $out, $localOut)
  # Coverage accounting: hashed = bytes read this run, cached = proven by an earlier run,
  # pending = deferred by a budget, fail = mount read/torn-read error (never claimed as verified).
  Write-Host ("TA-REMOTE-MANIFEST-HASH enabled={0} hashed={1} cached={2} pending={3} fail={4} bytes={5} budget_files={6} budget_bytes={7} budget_sec={8} cache={9} hung={10}" -f [int]$hzEnabled, $hashed, $hzCached, $hzPending, $hzFail, $hzBytesDone, $hzFiles, $hzBytes, $hzSec, $hzCachePath, $hzHung)
  # Stale rounds still advance hash coverage, but they are not a verified enumeration -> exit 2.
  # A refused round is the same class: nothing was published, so the node is not healthy.
  if ($enumRefused) { exit 2 }
  if ($staleEnum) { exit 2 }
  exit 0
}

# ---------------- Diff ----------------
if ($Mode -eq 'Diff') {
  $mp = Join-Path $syncDir 'manifest-pc.json'
  $me = Join-Path $syncDir (GetEcsManifestName)
  # ECS keeps the authoritative manifest-ecs-<host>.json on the local disk (writing multi-MB files through the
  # mount corrupts them, see RemoteManifest); prefer that copy and fall back to the shared one.
  if ($Side -eq 'ECS') {
    $opsRoot = GetOpsRoot $cfg
    if (-not $opsRoot) { $opsRoot = 'E:\ops\trae_agent' }
    $localEc = Join-Path (Join-Path $opsRoot 'exchange') (GetEcsManifestName)
    if ([System.IO.File]::Exists($localEc)) { $me = $localEc }
  }
  # Test-Path reports False for existing FILES on the rclone/WinFsp mount (directories answer True),
  # which would make Diff unreachable on ECS; .NET IO answers correctly on both local and mount paths.
  if (-not ([System.IO.File]::Exists($mp)) -or -not ([System.IO.File]::Exists($me))) {
    Write-Host 'TA-DIFF status=INDETERMINATE detail=missing_manifest fail_closed'
    exit 2
  }
  Write-Host ("TA-DIFF source pc={0} ecs={1}" -f $mp, $me)
  $pc = ((ReadText $mp) | ConvertFrom-Json)
  $ec = ((ReadText $me) | ConvertFrom-Json)
  # Key normalization: PC manifest rels use '\', rclone lsjson Path uses '/'. Unify to '/' or every
  # entry would be misclassified as PC_ONLY + ECS_ONLY.
  $pcMap = @{}
  foreach ($f in @($pc.files)) { $pcMap[([string]$f.rel).Replace('\', '/').TrimStart('/')] = $f }
  $ecMap = @{}
  foreach ($f in @($ec.files)) { $ecMap[([string]$f.rel).Replace('\', '/').TrimStart('/')] = $f }
  $all = @{}
  foreach ($k in $pcMap.Keys) { $all[$k] = $true }
  foreach ($k in $ecMap.Keys) { $all[$k] = $true }
  # same: strict sha256 match (authoritative). sameLax: md5 match (remote exposes no sha256).
  # sizeOnly: equal size but no hash on either side -> UNVERIFIED; kept in its own bucket so a same-size
  # edit can never be reported as SAME (this used to be folded into same_lax, which looked safe but was not).
  # hashUnavail: a hash is missing while sizes differ -> cannot be classified as equal.
  # mtimeDrift: content matches but remote mtime moved > 3s (async propagation or silent rewrite).
  $same = 0; $pconly = 0; $ecsonly = 0; $diverged = 0; $sameLax = 0
  $sizeOnly = 0; $hashUnavail = 0; $mtimeDrift = 0
  # Byte-level evidence is counted separately from "equal by definition": a file that is empty on both sides
  # is trivially equal and must never be reported as an MD5-verified match. Folding it into same_lax used to
  # make Diff claim integrity=MD5 while the SFTP backend returned zero hashes.
  $shaSame = 0; $md5Same = 0; $emptyEq = 0
  # CHURN: high-frequency state files owned by other subsystems (e.g. a scheduler appending artifacts
  # every few minutes). They are expected to differ between the PC snapshot and the ECS view, so counting
  # them as DIVERGED buries real drift in noise. Configured via sync.churn_globs ('/'-separated
  # wildcards). A CHURN hit is reported but never quarantined and never raises rc=1.
  $churn = 0
  $churnGlobs = @()
  try { $churnGlobs = @($cfg.sync.churn_globs) } catch { }
  $churnGlobs = @($churnGlobs | Where-Object { $null -ne $_ -and ([string]$_).Trim().Length -gt 0 })
  # STALE_MANIFEST: the ECS snapshot is written on an earlier round than the PC snapshot, so a write that
  # landed in between makes the two manifests disagree while the live file is already correct. Re-reading
  # the live file and matching it against the PC hash proves "snapshot is old", not "content is lost".
  # Bounded by sync.stale_manifest_max so a mass break degrades to plain DIVERGED instead of a full re-hash.
  $staleManifest = 0; $staleRecheck = 0; $pendingSnapshot = 0
  $staleCheck = $true; $staleMax = 50
  try { if ($null -ne $cfg.sync.stale_manifest_recheck) { $staleCheck = [bool]$cfg.sync.stale_manifest_recheck } } catch { }
  try { if ($null -ne $cfg.sync.stale_manifest_max) { $staleMax = [int]$cfg.sync.stale_manifest_max } } catch { }
  $tsPcUtc = [datetime]::MinValue; $tsEcUtc = [datetime]::MinValue
  try { $tsPcUtc = ([datetimeoffset]::Parse([string]$pc.ts, [Globalization.CultureInfo]::InvariantCulture)).UtcDateTime } catch { }
  try { $tsEcUtc = ([datetimeoffset]::Parse([string]$ec.ts, [Globalization.CultureInfo]::InvariantCulture)).UtcDateTime } catch { }
  $tsTag = Get-Date -Format 'yyyyMMddHHmmss'
  # E4: on ECS the shared dir is a read-only mount; spool quarantine/reports on the local ops
  # volume and publish via rclone after the round. PC side keeps direct writes.
  $spoolRoot = $syncDir
  if ($Side -eq 'ECS') { $spoolRoot = Join-Path (GetOpsRoot $cfg) 'exchange\sync-spool' }
  $qroot = Join-Path $spoolRoot ('quarantine\' + $tsTag + '\' + $Side.ToLower() + '-view')
  $qCount = 0
  $lines = New-Object System.Collections.ArrayList
  foreach ($k in ($all.Keys | Sort-Object)) {
    $inPc = $pcMap.ContainsKey($k)
    $inEc = $ecMap.ContainsKey($k)
    if ($inPc -and $inEc) {
      $p = $pcMap[$k]; $e = $ecMap[$k]
      $psha = ([string]$p.sha).ToUpper(); $esha = ([string]$e.sha).ToUpper()
      $pmd5 = ([string]$p.md5).ToUpper(); $emd5 = ([string]$e.md5).ToUpper()
      $matched = $false
      $kind = ''
      if ($psha -and $esha) {
        if ($psha -eq $esha) { $matched = $true; $kind = 'sha' }
      } elseif ($pmd5 -and $emd5) {
        # security-hard-coded I.6 exemption: md5 here is a consistency comparison, never a security use.
        if ($pmd5 -eq $emd5) { $matched = $true; $kind = 'md5' }
      } elseif (([long]$p.size) -eq ([long]$e.size)) {
        $matched = $true; $kind = 'size'
        # empty files are equal by definition; anything else is only UNVERIFIED at this point
        if ([long]$p.size -gt 0) { $sizeOnly++ } else { $emptyEq++ }
      } else {
        $hashUnavail++
      }
      if ($matched) {
        if ($kind -eq 'sha') { $same++; $shaSame++ }
        elseif ($kind -eq 'md5') { $sameLax++; $md5Same++ }
        else { $sameLax++ }
        $pmt = 0; $emt = 0
        try { $pmt = [long]$p.mtime } catch { }
        try { $emt = [long]$e.mtime } catch { }
        if (($pmt -gt 0) -and ($emt -gt 0) -and ([math]::Abs($pmt - $emt) -gt 30000000)) {
          $mtimeDrift++
          if ($mtimeDrift -le 50) { [void]$lines.Add('MTIME_DRIFT ' + $k) }
        }
      }
      else {
        $isChurn = $false
        foreach ($g in $churnGlobs) { if ($k -like ([string]$g)) { $isChurn = $true; break } }
        if ($isChurn) {
          $churn++
          [void]$lines.Add('CHURN ' + $k)
          Write-Host ("TA-DIFF class=CHURN path={0}" -f $k)
          continue
        }
        # Live re-check before calling it drift. Two snapshot artefacts look identical to real drift but are
        # not, and both are decided from the live file instead of the stale manifests:
        #   - live == PC hash                     -> STALE_MANIFEST   (ECS snapshot is old, bytes already correct)
        #   - live mtime later than BOTH snapshots -> PENDING_SNAPSHOT (PC snapshot predates a write that has
        #     not been re-captured yet; no snapshot can judge it, and the next PC manifest round settles it).
        # Neither raises rc=1 nor gets quarantined; a persistent mismatch keeps falling through to DIVERGED
        # on the next round once the snapshots are fresh again, so real drift is never masked for long.
        if ($staleCheck -and ($staleRecheck -lt $staleMax) -and ($psha.Length -eq 64)) {
          $staleRecheck++
          $liveOk = $false; $liveSeen = $false; $liveNewer = $false
          try {
            $live = Join-Path $root ($k.Replace('/', '\'))
            if ([System.IO.File]::Exists($live)) {
              $liveSeen = $true
              $liveOk = ((Get-FileHash -LiteralPath $live -Algorithm SHA256).Hash -eq $psha)
              if (-not $liveOk) {
                $refTs = [datetime]::MinValue
                if ($tsPcUtc -gt $refTs) { $refTs = $tsPcUtc }
                if ($tsEcUtc -gt $refTs) { $refTs = $tsEcUtc }
                if ($refTs -gt [datetime]::MinValue) {
                  $liveNewer = ([System.IO.File]::GetLastWriteTimeUtc($live)) -gt $refTs
                }
              }
            }
          } catch { $liveOk = $false }
          if ($liveOk) {
            $staleManifest++
            [void]$lines.Add('STALE_MANIFEST ' + $k)
            Write-Host ("TA-DIFF class=STALE_MANIFEST path={0}" -f $k)
            continue
          }
          if ($liveSeen -and $liveNewer) {
            $pendingSnapshot++
            [void]$lines.Add('PENDING_SNAPSHOT ' + $k)
            Write-Host ("TA-DIFF class=PENDING_SNAPSHOT path={0}" -f $k)
            continue
          }
        }
        $diverged++
        [void]$lines.Add('DIVERGED ' + $k)
        Write-Host ("TA-DIFF class=DIVERGED path={0}" -f $k)
        try {
          $srcFile = Join-Path $root ($k.Replace('/', '\'))
          if ([System.IO.File]::Exists($srcFile)) {
            $dst = Join-Path $qroot ($k.Replace('/', '\'))
            $dstDir = Split-Path -Parent $dst
            # Copy-Item from the mount fails with PathNotFound; .NET IO copy is the proven path.
            [System.IO.Directory]::CreateDirectory($dstDir) | Out-Null
            [System.IO.File]::WriteAllBytes($dst, [System.IO.File]::ReadAllBytes($srcFile))
            $qCount++
          }
        } catch {
          Write-Host ("TA-DIFF quarantine_error path={0}" -f $k)
        }
      }
    } elseif ($inPc) {
      $pconly++
      [void]$lines.Add('PC_ONLY ' + $k)
      Write-Host ("TA-DIFF class=PC_ONLY path={0}" -f $k)
    } else {
      $ecsonly++
      [void]$lines.Add('ECS_ONLY ' + $k)
      Write-Host ("TA-DIFF class=ECS_ONLY path={0}" -f $k)
    }
  }
  $repDir = Join-Path $spoolRoot 'reports'
  if (-not (Test-Path -LiteralPath $repDir)) { New-Item -ItemType Directory -Force -Path $repDir | Out-Null }
  $rep = Join-Path $repDir ('diff-' + $tsTag + '.txt')
  # integrity names the WEAKEST evidence that actually covered a NON-EMPTY file. Empty-file equality and
  # size equality are structural, not byte-level; only a sha/md5 match can justify HASH integrity.
  # PARTIAL is reported while the ECS-side hashing budget/cache has not yet covered every non-empty file:
  # a partial hash match must never be advertised as full SHA256 coverage.
  if ($shaSame -gt 0) {
    if ($sizeOnly -gt 0) { $integrity = 'SHA256_PARTIAL' } else { $integrity = 'SHA256' }
  }
  elseif ($md5Same -gt 0) {
    if ($sizeOnly -gt 0) { $integrity = 'MD5_PARTIAL' } else { $integrity = 'MD5' }
  }
  elseif ($sizeOnly -gt 0) { $integrity = 'SIZE_ONLY' }
  elseif ($emptyEq -gt 0) { $integrity = 'EMPTY_ONLY' }
  else { $integrity = 'NONE' }
  $header = ("ts={0} side={1} integrity={2} same={3} sha_same={4} md5_same={5} same_lax={6} size_only={7} empty_eq={8} mtime_drift={9} hash_unavailable={10} pc_only={11} ecs_only={12} diverged={13} churn={14} stale_manifest={15} pending_snapshot={16} pc_manifest_ts={17} ecs_manifest_ts={18}" -f (NowUtc), $Side, $integrity, $same, $shaSame, $md5Same, $sameLax, $sizeOnly, $emptyEq, $mtimeDrift, $hashUnavail, $pconly, $ecsonly, $diverged, $churn, $staleManifest, $pendingSnapshot, [string]$pc.ts, [string]$ec.ts)
  Set-Content -LiteralPath $rep -Value (@($header) + @($lines)) -Encoding UTF8
  # E4: publish the spooled report/quarantine to the shared dir via rclone (ECS side only).
  # Failure keeps the local copy and warns; it never changes the Diff exit code.
  if ($Side -eq 'ECS') {
    if (PublishFile $cfg $rep ('reports/diff-' + $tsTag + '.txt')) {
      Write-Host ("TA-DIFF report_published=reports/diff-{0}.txt" -f $tsTag)
    } else {
      Write-Host ("TA-DIFF warn=report_publish_failed local={0}" -f $rep)
    }
    if ($qCount -gt 0) {
      if (PublishTree $cfg $qroot ('quarantine/' + $tsTag + '/' + $Side.ToLower() + '-view')) {
        Write-Host ("TA-DIFF quarantine_published={0} files={1}" -f $qroot, $qCount)
      } else {
        Write-Host ("TA-DIFF warn=quarantine_publish_failed local={0}" -f $qroot)
      }
    }
  }
  Write-Host ("TA-DIFF-SUMMARY integrity={0} same={1} sha_same={2} md5_same={3} same_lax={4} size_only={5} empty_eq={6} mtime_drift={7} hash_unavailable={8} pc_only={9} ecs_only={10} diverged={11} churn={12} stale_manifest={13} pending_snapshot={14} report={15}" -f $integrity, $same, $shaSame, $md5Same, $sameLax, $sizeOnly, $emptyEq, $mtimeDrift, $hashUnavail, $pconly, $ecsonly, $diverged, $churn, $staleManifest, $pendingSnapshot, $rep)
  # exit 1: real content drift. exit 4: at least one non-empty file still has no byte-level evidence
  # (size-only equality, or a missing hash on both sides) -- the caller must treat that as "unverified",
  # never as "consistent". ECS-side hashing fills this in across daemon rounds via its state cache.
  if ($diverged -gt 0) { exit 1 }
  if (($sizeOnly + $hashUnavail) -gt 0) { Write-Host ('TA-DIFF integrity={0} byte_unverified_files={1} exit=4' -f $integrity, ($sizeOnly + $hashUnavail)); exit 4 }
  exit 0
}

# ---------------- Fleet (outside view: per-node generation / hash coverage / freshness) ----------------
# Why this exists: each node only audits itself, so a node whose toolchain predates self-update
# (the pre-V3.6 daemon had no step 0) never upgrades and keeps publishing manifests with no sha/md5
# and no stale field. Its own Diff then degrades to size/mtime comparison and can never prove byte
# equality -- invisibly. Fleet reads every manifest-*.json in the shared dir and reports generation
# (legacy vs current), SHA coverage and snapshot age per node, so one healthy node can flag the rest.
if ($Mode -eq 'Fleet') {
  $flEnabled = $true
  $minCov = 0.95
  $maxAgeMin = 60
  $expectedNodes = 0
  if ($null -ne $cfg.fleet) {
    if ($null -ne $cfg.fleet.enabled) { $flEnabled = [bool]$cfg.fleet.enabled }
    if ($null -ne $cfg.fleet.min_sha_coverage) { $minCov = [double]$cfg.fleet.min_sha_coverage }
    if ($null -ne $cfg.fleet.manifest_max_age_min) { $maxAgeMin = [int]$cfg.fleet.manifest_max_age_min }
    if ($null -ne $cfg.fleet.expected_nodes) { $expectedNodes = [int]$cfg.fleet.expected_nodes }
  }
  if (-not $flEnabled) { Write-Host 'TA-FLEET status=DISABLED exit=0'; exit 0 }
  $localTag = GetHostTag
  $inv = [System.Globalization.CultureInfo]::InvariantCulture
  $mf = @()
  try { $mf = @(Get-ChildItem -LiteralPath $syncDir -Filter 'manifest-*.json' -File -ErrorAction SilentlyContinue) } catch { $mf = @() }
  if ($mf.Count -eq 0) {
    Write-Host ('TA-FLEET status=INDETERMINATE detail=no_manifest_in_sync_dir dir={0} fail_closed' -f $syncDir)
    exit 2
  }
  $rows = New-Object System.Collections.ArrayList
  $okN = 0; $legacyN = 0; $lowN = 0; $staleN = 0; $badN = 0; $deadN = 0
  foreach ($f in $mf) {
    $mn = [string]$f.Name
    $tag = 'PC'
    if ($mn -like 'manifest-ecs-*.json') { $tag = $mn.Substring(13, $mn.Length - 18) }
    if (-not $tag) { $tag = 'UNKNOWN' }
    $isLocal = 0
    if ($tag -eq $localTag) { $isLocal = 1 }
    $ts = ''; $files = 0; $cov = 0.0; $gen = 'unknown'; $ageMin = -1; $status = 'OK'; $kind = ''
    # hash_fail = -1 means the writer publishes no hash block (old toolchain); >=0 is its per-round
    # mount read failure count, which is what separates a broken mount from an old toolchain.
    $hashFail = -1; $hashErr = ''; $hashNew = -1
    try {
      $j = (ReadText $f.FullName) | ConvertFrom-Json
      $ts = [string]$j.ts
      $arr = @()
      if ($null -ne $j.files) { $arr = @($j.files) }
      $files = $arr.Count
      if ($null -ne $j.PSObject.Properties['hash']) {
        $hj = $j.hash
        if ($null -ne $hj.PSObject.Properties['fail']) { $hashFail = [int]$hj.fail }
        if ($null -ne $hj.PSObject.Properties['hashed']) { $hashNew = [int]$hj.hashed }
        if ($null -ne $hj.PSObject.Properties['err']) { $hashErr = [string]$hj.err }
      }
      $withSha = @($arr | Where-Object { $_.sha }).Count
      if ($files -gt 0) { $cov = [math]::Round(($withSha / $files), 4) } else { $cov = 1.0 }
      # Generation marker: V3.6+ RemoteManifest always records stale + host; their absence means the
      # writer's toolchain predates self-update and will never upgrade itself. The PC manifest is the
      # authoritative side and never carries those fields by design, so it is classified separately.
      if ($tag -eq 'PC') { $gen = 'authoritative' }
      elseif (($null -ne $j.PSObject.Properties['stale']) -and ($null -ne $j.PSObject.Properties['host'])) { $gen = 'current' }
      else { $gen = 'legacy' }
      try {
        $t = [datetime]::Parse($ts, $inv, [System.Globalization.DateTimeStyles]::AdjustToUniversal)
        $ageMin = [int][math]::Round(((Get-Date).ToUniversalTime() - $t).TotalMinutes, 0)
      } catch { $ageMin = -1 }
    } catch {
      $status = 'PARSE_ERROR'; $kind = 'UNREADABLE_MANIFEST'; $badN++
    }
    if ($status -eq 'OK') {
      if ($gen -eq 'legacy') { $status = 'LEGACY'; $kind = 'LEGACY_NODE'; $legacyN++ }
      # Mount-dead test: every file that was actually attempted this round failed (hashed==0 with
      # fail>0), or literally every file failed. The warm cache would otherwise keep sha_coverage high
      # and let a node with an unreadable mount report OK - which is exactly how the K box hid its
      # broken C:\ mount (enumeration fine, not one byte hashable).
      elseif (($hashFail -ge 0) -and ($files -gt 0) -and ((($hashFail -ge $files)) -or (($hashFail -gt 0) -and ($hashNew -eq 0)))) { $status = 'HASH_DEAD'; $kind = 'MOUNT_UNREADABLE'; $deadN++ }
      elseif ($cov -lt $minCov) { $status = 'HASH_LOW'; $kind = 'HASH_COVERAGE_LOW'; $lowN++ }
      elseif (($ageMin -lt 0) -or ($ageMin -gt $maxAgeMin)) { $status = 'STALE'; $kind = 'STALE_SNAPSHOT'; $staleN++ }
      else { $okN++ }
    }
    [void]$rows.Add(@{ host = $tag; local = $isLocal; manifest = $mn; ts = $ts; age_min = $ageMin; files = $files; sha_coverage = $cov; generation = $gen; status = $status; hash_new = $hashNew; hash_fail = $hashFail; hash_err = $hashErr })
    Write-Host ("TA-FLEET host={0} local={1} gen={2} ts={3} age_min={4} files={5} sha_coverage={6} hash_new={7} hash_fail={8} status={9}" -f $tag, $isLocal, $gen, $ts, $ageMin, $files, $cov, $hashNew, $hashFail, $status)
    if ($kind) { Write-Host ("TA-FLEET-ALERT host={0} kind={1} sha_coverage={2} hash_err={3} manifest={4}" -f $tag, $kind, $cov, $hashErr, $mn) }
  }
  $missing = 0
  if (($expectedNodes -gt 0) -and ($rows.Count -lt $expectedNodes)) {
    $missing = $expectedNodes - $rows.Count
    Write-Host ("TA-FLEET-ALERT kind=MISSING_NODE expected={0} observed={1}" -f $expectedNodes, $rows.Count)
  }
  $fsPath = Join-Path $syncDir 'fleet-status.json'
  $doc = @{ ts = (NowUtc); observer = $localTag; expected_nodes = $expectedNodes; observed = $rows.Count; ok = $okN; legacy = $legacyN; hash_low = $lowN; hash_dead = $deadN; stale = $staleN; parse_error = $badN; missing = $missing; nodes = @($rows) }
  # Iron rule 5: the mount denies in-place overwrite (Access denied on an existing file), so the
  # authoritative copy goes to the ECS local disk first and is then published by rclone --inplace,
  # the same path RemoteManifest uses for its multi-MB manifest.
  $fsOk = $false
  $opsRootF = GetOpsRoot $cfg
  if (-not $opsRootF) { $opsRootF = 'E:\ops\trae_agent' }
  $exDirF = Join-Path $opsRootF 'exchange'
  $localFs = Join-Path $exDirF 'fleet-status.json'
  try {
    if (-not (Test-Path -LiteralPath $exDirF)) { New-Item -ItemType Directory -Force -Path $exDirF | Out-Null }
    Set-Content -LiteralPath $localFs -Value ($doc | ConvertTo-Json -Depth 5) -Encoding UTF8
    $fsOk = $true
  } catch { $fsOk = $false }
  if ($fsOk) {
    $rrm = ''
    if ($null -ne $cfg.sync_remote -and $cfg.sync_remote.remote_root) { $rrm = [string]$cfg.sync_remote.remote_root }
    $rcE = ''
    if ($null -ne $cfg.sync_remote -and $cfg.sync_remote.rclone_path) { $rcE = [string]$cfg.sync_remote.rclone_path }
    if (-not $rcE) {
      $rcC = Get-Command rclone -ErrorAction SilentlyContinue
      if ($rcC) { $rcE = $rcC.Source }
    }
    if (-not $rcE -and (Test-Path -LiteralPath 'C:\mnt\rclone\rclone.exe')) { $rcE = 'C:\mnt\rclone\rclone.exe' }
    if ($rrm -and $rcE) {
      $fsRemote = $rrm.TrimEnd('/') + '/' + ([string]$cfg.sync_dir_name) + '/fleet-status.json'
      $prevEapF = $ErrorActionPreference
      $ErrorActionPreference = 'Continue'
      try {
        & $rcE copyto $localFs $fsRemote --inplace 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { $fsOk = $false }
      } catch { $fsOk = $false } finally { $ErrorActionPreference = $prevEapF }
    } else {
      # No rclone remote configured: fall back to a direct mount write (works only where ACLs allow it).
      try { Set-Content -LiteralPath $fsPath -Value ($doc | ConvertTo-Json -Depth 5) -Encoding UTF8 } catch { $fsOk = $false }
    }
  }
  Write-Host ("TA-FLEET-SUMMARY nodes={0} ok={1} legacy={2} hash_low={3} hash_dead={4} stale={5} parse_error={6} missing={7} expected={8} out={9} written={10}" -f $rows.Count, $okN, $legacyN, $lowN, $deadN, $staleN, $badN, $missing, $expectedNodes, $fsPath, [int]$fsOk)
  if (-not $fsOk) { Write-Host 'TA-FLEET warn=fleet_status_write_failed' }
  # HASH_DEAD (mount unreadable) is a hard failure: the node's enumeration is right but not one byte
  # could be hashed, so cross-host verification is blind there. Counting it keeps Fleet exit codes honest
  # instead of letting a mount-dead box ride along as unknown.
  if (($legacyN + $lowN + $deadN + $staleN + $badN + $missing) -gt 0) { exit 2 }
  exit 0
}

# ---------------- Rules (iron-rule enforcement, report location only, never values) ----------------
if ($Mode -eq 'Rules') {
  # Iron rule 2: Get-ChildItem -Recurse on the P: mount (C:\mnt\pcweb) hangs. Rules is a PC-side scan only,
  # so refuse the ECS view the same way Manifest does instead of silently enumerating the mount.
  if ($Side -eq 'ECS') {
    Write-Host 'TA-RULES status=REFUSED detail=ecs_rules_forbidden use=PC exit=3'
    exit 3
  }
  $script:hits = 0
  $secretRe = '(?i)(api[_-]?key|apikey|secret|password|passwd|private[_-]?key|access[_-]?key)\s*[:=]\s*["'']?[A-Za-z0-9+/=_\-]{12,}'
  $exts = @{}
  foreach ($e in @($cfg.guard.scan_ext)) { $exts[[string]$e.ToLower()] = $true }
  $rootLen = $root.Length
  $syncName = ([string]$cfg.sync_dir_name).ToLower()
  Get-ChildItem -LiteralPath $root -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
    $f = $_
    if ($f.Length -gt 1048576) { return }
    if (-not $exts.ContainsKey($f.Extension.ToLower())) { return }
    $rel = $f.FullName.Substring($rootLen).TrimStart('\')
    $segs = $rel -split '\\'
    for ($i = 0; $i -lt ($segs.Length - 1); $i++) {
      if ($segs[$i].ToLower() -eq $syncName) { return }
      if ($segs[$i].ToLower() -eq '.git') { return }
    }
    if (($segs.Length -eq 1) -and ($f.Name -match '^(probe.*\.ps1|.*\.tmp|.*-probe-.*)$')) {
      $script:hits++
      Write-Host ("TA-RULES hit=temp_litter file={0}" -f $rel)
    }
    try {
      $ln = 0
      Get-Content -LiteralPath $f.FullName -Encoding UTF8 -TotalCount 5000 -ErrorAction SilentlyContinue | ForEach-Object {
        $ln++
        if ($_ -match $secretRe) {
          $script:hits++
          Write-Host ("TA-RULES hit=secret file={0} line={1}" -f $rel, $ln)
        }
      }
    } catch { }
  }
  Write-Host ("TA-RULES-SUMMARY hits={0}" -f $script:hits)
  if ($script:hits -gt 0) { exit 1 } else { exit 0 }
}

# ---------------- Verify (ECS side: targeted spot-check vs manifest-pc; NO P: enumeration, iron rule 2) ----------------
if ($Mode -eq 'Verify') {
  $mp = Join-Path $syncDir 'manifest-pc.json'
  if (-not ([System.IO.File]::Exists($mp))) {
    Write-Host 'TA-VERIFY status=INDETERMINATE detail=missing_manifest_pc fail_closed'
    exit 2
  }
  $pc = ((ReadText $mp) | ConvertFrom-Json)
  $entries = @($pc.files | Sort-Object -Property rel)
  $total = $entries.Count
  $sampleN = 100
  $vs = $cfg.guard.verify_sample
  if ($null -ne $vs) { $sampleN = [int]$vs }
  $opsState = Join-Path (GetOpsRoot $cfg) 'state'
  try { New-Item -ItemType Directory -Force -Path $opsState | Out-Null } catch { }
  $offFile = Join-Path $opsState 'verify-offset.txt'
  $offset = 0
  if (Test-Path -LiteralPath $offFile) { try { $offset = [int]((Get-Content -LiteralPath $offFile -Raw).Trim()) } catch { $offset = 0 } }
  if (($total -eq 0) -or ($offset -ge $total)) { $offset = 0 }
  $nowTicks = (Get-Date).ToUniversalTime().Ticks
  $ok = 0; $missing = 0; $mismatch = 0; $fresh = 0; $checked = 0; $retried = 0; $staleBaseline = 0
  # BASELINE_STALE cross-check table: manifest-pc.json can legitimately lag behind PC-side edits, so a
  # size mismatch alone does not prove drift. The ECS view (manifest-ecs-<host>.json, rclone
  # remote-direct) is used as the second opinion; only reason=size is downgradeable, sha conflicts
  # always stay fail-closed.
  $ecsSizeByRel = @{}
  try {
    $ecsCands = @()
    $mfName = GetEcsManifestName
    $opsR = GetOpsRoot $cfg
    if ($opsR) { $ecsCands += (Join-Path (Join-Path $opsR 'exchange') $mfName) }
    $ecsCands += (Join-Path $syncDir $mfName)
    foreach ($cand in $ecsCands) {
      if (-not ([System.IO.File]::Exists($cand))) { continue }
      $em = ((ReadText $cand) | ConvertFrom-Json)
      foreach ($fe in @($em.files)) {
        if ($null -eq $fe) { continue }
        $ecsSizeByRel[([string]$fe.rel).Replace('\', '/')] = [long]$fe.size
      }
      break
    }
  } catch { Write-Host 'TA-VERIFY warn=manifest_ecs_unavailable baseline_stale_check_off' }
  # E4: quarantine spool -- local ops volume on ECS (read-only mount), published once after the round.
  $vTsTag = Get-Date -Format 'yyyyMMddHHmmss'
  $vSpool = $syncDir
  if ($Side -eq 'ECS') { $vSpool = Join-Path (GetOpsRoot $cfg) 'exchange\sync-spool' }
  $vqroot = Join-Path $vSpool ('quarantine\' + $vTsTag + '\ecs-view')
  $vqCount = 0
  for ($i = 0; ($i -lt $sampleN) -and ($i -lt $total); $i++) {
    $idx = ($offset + $i) % $total
    $e = $entries[$idx]
    $rel = [string]$e.rel
    $ageSec = ($nowTicks - [long]$e.mtime) / 10000000.0
    if ($ageSec -lt 120) { $fresh++; continue }
    $checked++
    $p = Join-Path $root $rel
    if (-not ([System.IO.File]::Exists($p))) {
      $missing++
      Write-Host ("TA-VERIFY class=MISSING_ON_ECS path={0}" -f $rel)
      continue
    }
    try {
      # Get-Item / Get-FileHash raise PathNotFound on the rclone/WinFsp mount even for existing files,
      # so size and SHA256 are derived from raw bytes read through .NET IO (same path as ReadText).
      $bytes = [System.IO.File]::ReadAllBytes($p)
      $mm = $false; $reason = ''
      if ([long]$bytes.Length -ne [long]$e.size) { $mm = $true; $reason = 'size' }
      else {
        $alg = [System.Security.Cryptography.SHA256]::Create()
        try { $h = [System.BitConverter]::ToString($alg.ComputeHash($bytes)).Replace('-', '') } finally { $alg.Dispose() }
        if ([string]$h -ne ([string]$e.sha).ToUpper()) { $mm = $true; $reason = 'sha' }
      }
      if ($mm) {
        # Transient-false-positive guard: one ReadAllBytes pass can catch the mount mid-propagation
        # (observed: 30 of 31 size mismatches were byte-identical on a second read). Wait past the
        # ~3s async propagation window and re-read once; only a persistent difference is real drift.
        Start-Sleep -Milliseconds 1500
        if ([System.IO.File]::Exists($p)) {
          $bytes = [System.IO.File]::ReadAllBytes($p)
          $mm = $false; $reason = ''
          if ([long]$bytes.Length -ne [long]$e.size) { $mm = $true; $reason = 'size' }
          else {
            $alg = [System.Security.Cryptography.SHA256]::Create()
            try { $h = [System.BitConverter]::ToString($alg.ComputeHash($bytes)).Replace('-', '') } finally { $alg.Dispose() }
            if ([string]$h -ne ([string]$e.sha).ToUpper()) { $mm = $true; $reason = 'sha' }
          }
          if (-not $mm) { $retried++ }
        }
      }
      $staleHit = $false
      if ($mm -and ($reason -eq 'size')) {
        # Second opinion: if the ECS view of the same rel agrees with the bytes just read, the PC
        # manifest entry is stale (legitimate PC-side edit) rather than the file being wrong.
        # Visible but non-failing; sha conflicts are never downgraded (fail-closed).
        $k = $rel.Replace('\', '/')
        if ($ecsSizeByRel.ContainsKey($k) -and ([long]$ecsSizeByRel[$k] -eq [long]$bytes.Length)) {
          $staleHit = $true
          $mm = $false
        }
      }
      if ($mm) {
        $mismatch++
        Write-Host ("TA-VERIFY class=HASH_MISMATCH path={0} reason={1}" -f $rel, $reason)
        try {
          $dst = Join-Path $vqroot $rel
          $dstDir = Split-Path -Parent $dst
          # Copy-Item from the mount fails with PathNotFound; .NET IO copy is the proven path.
          [System.IO.Directory]::CreateDirectory($dstDir) | Out-Null
          [System.IO.File]::WriteAllBytes($dst, $bytes)
          $vqCount++
        } catch { Write-Host ("TA-VERIFY quarantine_error path={0}" -f $rel) }
      } elseif ($staleHit) {
        $staleBaseline++
        Write-Host ("TA-VERIFY class=BASELINE_STALE path={0} reason=size pc_size={1} actual_size={2}" -f $rel, $e.size, $bytes.Length)
      } else { $ok++ }
    } catch {
      $missing++
      Write-Host ("TA-VERIFY class=READ_ERROR path={0}" -f $rel)
    }
  }
  # E4: publish spooled quarantine via rclone (ECS side only); failure warns, never changes exit code.
  if (($Side -eq 'ECS') -and ($vqCount -gt 0)) {
    if (PublishTree $cfg $vqroot ('quarantine/' + $vTsTag + '/ecs-view')) {
      Write-Host ("TA-VERIFY quarantine_published={0} files={1}" -f $vqroot, $vqCount)
    } else {
      Write-Host ("TA-VERIFY warn=quarantine_publish_failed local={0}" -f $vqroot)
    }
  }
  $newOff = 0
  if ($total -gt 0) { $newOff = ($offset + $sampleN) % $total }
  # Fail-visible: a swallowed write error silently freezes the rotating window on the same sample forever
  # (observed: running as an interactive identity on E: left the offset at 2300 while the run reported
  # offset_next=2400, so every round re-checked the same files and coverage never advanced).
  $offPersisted = $newOff
  try {
    [System.IO.File]::WriteAllText($offFile, [string]$newOff, (New-Object System.Text.UTF8Encoding($false)))
  } catch {
    $offPersisted = $offset
    Write-Host ("TA-VERIFY warn=offset_persist_failed file={0} wanted={1} kept={2}" -f $offFile, $newOff, $offset)
  }
  $offOk = 0
  if ($offPersisted -eq $newOff) { $offOk = 1 }
  Write-Host ("TA-VERIFY-SUMMARY checked={0} ok={1} missing={2} mismatch={3} skipped_fresh={4} total={5} offset_next={6} offset_persisted={7} retried={8} baseline_stale={9}" -f $checked, $ok, $missing, $mismatch, $fresh, $total, $newOff, $offOk, $retried, $staleBaseline)
  if (($missing -gt 0) -or ($mismatch -gt 0)) { exit 1 } else { exit 0 }
}

# ---------------- Canary (PC side: write canary, wait ack, measure roundtrip) ----------------
if ($Mode -eq 'Canary') {
  if (-not (Test-Path -LiteralPath $syncDir)) { New-Item -ItemType Directory -Force -Path $syncDir | Out-Null }
  $id = [guid]::NewGuid().ToString('N').Substring(0,10)
  $cf = Join-Path $syncDir ('canary-' + $id + '.txt')
  # Dual-host (V3.6): each ECS box answers with its own host-suffixed ack, so the PC waits for the
  # first responder of any box and records which one answered (attribution for evolve sampling).
  $ackFilter = 'ack-' + $id + '-*.txt'
  $t0 = Get-Date
  Set-Content -LiteralPath $cf -Value ('t0=' + $t0.ToUniversalTime().ToString('o')) -Encoding UTF8
  $deadline = $t0.AddSeconds($TimeoutSec)
  $ok = $false
  $responder = ''
  while ((Get-Date) -lt $deadline) {
    $hit = @(Get-ChildItem -LiteralPath $syncDir -Filter $ackFilter -File -ErrorAction SilentlyContinue)
    if ($hit.Count -gt 0) {
      $ok = $true
      $responder = ($hit[0].BaseName -replace ('^ack-' + $id + '-'), '')
      break
    }
    Start-Sleep -Milliseconds 500
  }
  $ms = [long]((Get-Date) - $t0).TotalMilliseconds
  $status = 'TIMEOUT'
  if ($ok) { $status = 'OK' }
  $led = Join-Path $syncDir 'ledger-pc.jsonl'
  try {
    $e = @{ ts = (NowUtc); host = $env:COMPUTERNAME; kind = 'canary'; id = $id; responder = $responder; status = $status; roundtrip_ms = $ms }
    Add-Content -LiteralPath $led -Value ($e | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
  } catch { }
  Write-Host ("TA-CANARY id={0} status={1} roundtrip_ms={2} timeout_sec={3} responder={4}" -f $id, $status, $ms, $TimeoutSec, $responder)
  if ($ok) { exit 0 } else { exit 1 }
}

# ---------------- Ack (ECS side: answer pending canaries; never delete, copy/write only) ----------------
if ($Mode -eq 'Ack') {
  if (-not (Test-Path -LiteralPath $syncDir)) {
    Write-Host 'TA-ACK status=NO_SYNC_DIR'
    exit 1
  }
  $script:n = 0
  $hostTag = GetHostTag
  # E4: on ECS the mount is read-only, so acks are spooled on the local ops volume and published
  # via rclone. The spool doubles as the dedup ledger: Test-Path on mount FILES always returns
  # False, which made the old code attempt (and silently fail) every ack every round.
  $ackSpool = Join-Path (GetOpsRoot $cfg) 'exchange\acks'
  if ($Side -eq 'ECS') {
    if (-not (Test-Path -LiteralPath $ackSpool)) { New-Item -ItemType Directory -Force -Path $ackSpool | Out-Null }
  }
  $cans = @(Get-ChildItem -LiteralPath $syncDir -Filter 'canary-*.txt' -File -ErrorAction SilentlyContinue)
  foreach ($c in $cans) {
    # Dual-host (V3.6): ack-<id>-<COMPUTERNAME>.txt, so each box answers for itself and the PC can
    # attribute the roundtrip. Both boxes answer every canary; neither overwrites the other.
    $cid = ($c.Name -replace '^canary-', '') -replace '\.txt$', ''
    $ackName = 'ack-' + $cid + '-' + $hostTag + '.txt'
    if ($Side -eq 'ECS') {
      $localAck = Join-Path $ackSpool $ackName
      if ([System.IO.File]::Exists($localAck)) { continue }
      try {
        Set-Content -LiteralPath $localAck -Value ('t1=' + (NowUtc) + ' host=' + $hostTag) -Encoding UTF8
        if (PublishFile $cfg $localAck $ackName) {
          $script:n++
          Write-Host ("TA-ACK canary={0} ack={1}" -f $c.Name, $ackName)
        } else {
          # Drop the staging file so the next round retries; local-disk delete is allowed (iron rule 3
          # restricts the mount only).
          Remove-Item -LiteralPath $localAck -Force -ErrorAction SilentlyContinue
          Write-Host ("TA-ACK warn=ack_publish_failed canary={0}" -f $c.Name)
        }
      } catch { }
    } else {
      $ackPath = Join-Path $syncDir $ackName
      if (-not (Test-Path -LiteralPath $ackPath)) {
        try {
          Set-Content -LiteralPath $ackPath -Value ('t1=' + (NowUtc) + ' host=' + $hostTag) -Encoding UTF8
          $script:n++
          Write-Host ("TA-ACK canary={0} ack={1}" -f $c.Name, $ackName)
        } catch { }
      }
    }
  }
  if ($cans.Count -gt 100) { Write-Host 'TA-ACK CLEANUP-NEEDED canary_count_over_100_use_rclone' }
  Write-Host ("TA-ACK-SUMMARY acked={0} pending_canaries={1}" -f $script:n, $cans.Count)
  exit 0
}
