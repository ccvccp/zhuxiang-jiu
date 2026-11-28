# READ-ONLY attribution probe: why did backend8147 restart on 8.147.66.237 (zyjiu.com)
# between 2026-11-11 04:20:33 and 2026-11-11 04:58:46 ?
#
# Evidence that a restart happened -- BOTH pids drifted:
#   probe ENVSHAPE8147 (t-wl072q2h0cuh91c) 04:20:33 -> nssm host pid=1756, python pid=3280
#   run   ENVDEDUP8147 (t-wl072q5vpspl8n4) 04:58:46 -> nssm host pid=2764, python pid=6956
# The de-dup script contains no Restart-Service / nssm restart / Stop-Process call and only
# ever READS the service state, so the restart came from somewhere else. This probe separates
# the four candidate causes instead of guessing:
#   A. whole-machine reboot     -> LastBootUpTime inside the window; Kernel-Power 41;
#                                  User32 1074 names the initiating process + user + reason
#   B. hand/script restart      -> SCM 7036 stopped+running pair, and NO 7031/7034
#   C. app exit + nssm relaunch -> SCM 7031/7034; nssm AppExit=Restart; AppRestartDelay>0;
#                                  traceback at the tail of AppStderr
#   D. crash / OOM              -> Application log 1000 (Application Error), 1001 (WER),
#                                  1026 (.NET Runtime); System log Resource-Exhaustion 2004
#
# THIS SCRIPT WRITES NOTHING: no file, no registry value, no service state change, no delete.
# $ErrorActionPreference is 'Continue' on purpose -- a read-only probe should collect as much
# as possible rather than abort on the first unavailable source.
#
# Disclosure discipline (security hard rules: no hardcoded secrets / log masking):
#   * nssm AppEnvironmentExtra is NEVER read and NEVER printed -- only its presence, as a bool.
#   * only WHITELISTED Parameters value names are read; each goes through Mask(), and if a
#     credential-looking token still survives masking only len + sha256[:16] is emitted.
#   * .env content is never printed: bytes / sha256 / mtime only.
#   * every log tail line is masked before it reaches the wire.
#   * EventId is authoritative. Message text is localised zh-CN and the cloud assistant may
#     mangle its encoding, so no conclusion is ever drawn from wording alone.
#
# Output budget: the cloud assistant truncates the Output field, so every list below is capped
# (SCM 30, window 25/log, tails 20 lines) and messages are clipped.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$SvcName   = 'backend8147'
$RegPath   = 'HKLM:\SYSTEM\CurrentControlSet\Services\backend8147\Parameters'
$EnvPath   = 'C:\backend\.env'
$WantSha   = 'C98CF08F6E0080CF6BC97BF54C23294B3E3E333E084044E93EB70EDDB286C39A'
$BakPath   = 'C:\backend\.env.bak-dedup-20261111045846'
$TempDir   = 'C:\Windows\TEMP'
$WinStart  = [datetime]'2026-11-11 03:50:00'
$WinEnd    = [datetime]'2026-11-11 05:30:00'
$Back      = (Get-Date).AddDays(-3)
$Whitelist = @('Application', 'AppParameters', 'AppDirectory', 'AppStdout', 'AppStderr', 'AppExit', 'AppRestartDelay', 'AppThrottle')
$IdMeaning = @{
    41   = 'Kernel-Power: machine stopped/restarted WITHOUT a clean shutdown'
    1074 = 'User32: a process initiated shutdown/restart -- NAMES THE INITIATOR'
    6005 = 'Event Log started (machine came up)'
    6006 = 'Event Log stopped cleanly (clean shutdown)'
    6008 = 'the previous shutdown was unexpected'
    109  = 'kernel-initiated shutdown'
}

$Findings = New-Object System.Collections.ArrayList

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Note($m) { [void]$Findings.Add([string]$m); Write-Host ('    * ' + $m) }

function FmtDate($d) {
    if ($null -eq $d) { return '<null>' }
    try { return ([datetime]$d).ToString('yyyy-MM-dd HH:mm:ss') } catch { return '<unparseable>' }
}

function ShaBytes([byte[]]$b) {
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash($b)
    return (([BitConverter]::ToString($h)) -replace '-', '')
}

function Sha16([string]$s) {
    $b = [Text.Encoding]::UTF8.GetBytes([string]$s)
    return (ShaBytes $b).Substring(0, 16)
}

# scrub anything credential-shaped out of free text before it is printed
function Mask([string]$s) {
    $r = [string]$s
    $r = [regex]::Replace($r, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
    $r = [regex]::Replace($r, '\b[0-9a-fA-F]{32,}\b', '<HEX>')
    return $r
}

# belt and braces: if a credential-looking token survived Mask(), emit fingerprint only
function SafeStr([string]$s) {
    $t = Mask $s
    if ($t -match '(?i)(secret|password|passwd|token|api_key|apikey|access_key|authorization)') {
        return ('<REDACTED len=' + $s.Length + ' fp=' + (Sha16 $s) + '>')
    }
    return $t
}

function Flat([string]$s, [int]$max) {
    $m = [string]$s
    $m = $m -replace "`r`n", ' | '
    $m = $m -replace "`n", ' | '
    $m = $m -replace "`r", ' | '
    $m = $m -replace '\s+', ' '
    if ($m.Length -gt $max) { $m = $m.Substring(0, $max) + '...' }
    return $m.Trim()
}

# @($null).Count is 1, not 0 -- every Get-WinEvent result is filtered through Where-Object
# so an empty/failed query cannot manufacture a phantom count.
function EvList([hashtable]$filter) {
    return @(Get-WinEvent -FilterHashtable $filter -ErrorAction SilentlyContinue | Where-Object { $_ })
}

function FileLine([string]$p, [string]$label) {
    if (-not (Test-Path -LiteralPath $p)) { Info ($label + ' MISSING ' + $p); return $false }
    $b = [IO.File]::ReadAllBytes($p)
    $fi = Get-Item -LiteralPath $p
    Info ($label + ' ' + $p + ' bytes=' + $b.Length + ' sha256=' + (ShaBytes $b) + ' lastWrite=' + (FmtDate $fi.LastWriteTime))
    return $true
}

function TailMasked([string]$lp, [int]$take, [int]$lines) {
    if (-not $lp -or $lp.Trim() -eq '') { Info 'logPath=<empty>'; return }
    if (-not (Test-Path -LiteralPath $lp)) { Info ('logPath=' + $lp + ' MISSING'); return }
    $fi = Get-Item -LiteralPath $lp
    Info ('logPath=' + $lp + ' bytes=' + $fi.Length + ' lastWrite=' + (FmtDate $fi.LastWriteTime))
    $n = [int][Math]::Min($take, $fi.Length)
    if ($n -le 0) { Info 'logPath is empty'; return }
    $buf = New-Object byte[] $n
    $read = 0
    try {
        # Share=ReadWrite: nssm may still hold this file open for appending
        $fs = [IO.File]::Open($lp, 'Open', 'Read', 'ReadWrite')
        try {
            [void]$fs.Seek(-$n, 'End')   # [void]: a bare method call would pollute the pipeline
            $read = $fs.Read($buf, 0, $n)
        } finally { $fs.Close() }
    } catch {
        Info ('could not open log for reading: ' + (Flat $_.Exception.Message 160))
        return
    }
    $txt = [Text.Encoding]::UTF8.GetString($buf, 0, $read)
    $rows = @($txt -split "`r`n|`n|`r" | Where-Object { $_.Trim() -ne '' })
    $show = @($rows | Select-Object -Last $lines)
    Info ('tailRows=' + $rows.Count + ' showing=' + $show.Count + ' (masked)')
    foreach ($r in $show) { Info ('  | ' + (SafeStr (Flat ([string]$r) 240))) }
}

Write-Host ('probe=REBOOT8147 target=' + $SvcName + ' mode=READ-ONLY')
Write-Host ('windowStart=' + (FmtDate $WinStart) + ' windowEnd=' + (FmtDate $WinEnd))

# ---------------------------------------------------------------- 1
Step '[1/9] clock, boot time, uptime  (whole-machine reboot vs service-level restart)'
$os = @(Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction SilentlyContinue)
if ($os.Count -ge 1) {
    $o = $os[0]
    $boot = $o.LastBootUpTime
    $now = $o.LocalDateTime
    Info ('lastBootUpTime=' + (FmtDate $boot) + ' localDateTime=' + (FmtDate $now))
    try {
        $up = ($now - $boot).TotalHours
        Info ('uptimeHours=' + [math]::Round($up, 2))
    } catch { Info 'uptimeHours=<n/a>' }
    Info ('csName=' + $o.CSName + ' version=' + $o.Version + ' freePhysMB=' + [math]::Round($o.FreePhysicalMemory / 1024, 0) + ' totalPhysMB=' + [math]::Round($o.TotalVisibleMemorySize / 1024, 0))
    $inWin = $false
    try { $inWin = ($boot -ge $WinStart) -and ($boot -le $WinEnd) } catch { $inWin = $false }
    Info ('BOOT_INSIDE_WINDOW=' + $inWin)
    if ($inWin) {
        Note ('VERDICT-A: the WHOLE MACHINE rebooted inside the window (boot ' + (FmtDate $boot) + ') -- not a service-only restart')
    } else {
        Note ('whole-machine reboot ruled out for this window (last boot ' + (FmtDate $boot) + ') -- restart was service-level')
    }
} else {
    Info 'Win32_OperatingSystem unavailable'
    Note 'could not read boot time -- cause A (machine reboot) is UNRESOLVED'
}

# ---------------------------------------------------------------- 2
Step '[2/9] service state, start mode, host pid'
$SvcHostPid = 0
$svcArr = @(Get-Service -Name $SvcName -ErrorAction SilentlyContinue)
if ($svcArr.Count -ge 1) { Info ('Get-Service status=' + $svcArr[0].Status + ' name=' + $svcArr[0].Name) } else { Info 'Get-Service found nothing' }
$wmiSvc = @(Get-CimInstance -ClassName Win32_Service -Filter ("Name='" + $SvcName + "'") -ErrorAction SilentlyContinue)
if ($wmiSvc.Count -eq 1) {
    $w = $wmiSvc[0]
    Info ('state=' + $w.State + ' startMode=' + $w.StartMode + ' started=' + $w.Started + ' startName=' + $w.StartName + ' processId=' + $w.ProcessId)
    Info ('pathName=' + (SafeStr (Flat ([string]$w.PathName) 240)))
    try { $SvcHostPid = [int]$w.ProcessId } catch { $SvcHostPid = 0 }
} else {
    Info ('Win32_Service returned ' + $wmiSvc.Count + ' rows for ' + $SvcName)
}
Info ('currentHostPid=' + $SvcHostPid + '  (probe saw 1756 at 04:20:33, dedup saw 2764 at 04:58:46)')

# ---------------------------------------------------------------- 3
Step '[3/9] process creation times -- pinpoints the exact restart moment'
if ($SvcHostPid -gt 0) {
    $hp = @(Get-Process -Id $SvcHostPid -ErrorAction SilentlyContinue)
    if ($hp.Count -eq 1) {
        $st = '<n/a>'
        try { $st = $hp[0].StartTime.ToString('yyyy-MM-dd HH:mm:ss') } catch { $st = '<denied>' }
        Info ('host pid=' + $hp[0].Id + ' name=' + $hp[0].ProcessName + ' start=' + $st)
        Note ('service host process started at ' + $st + ' -- this IS the restart timestamp')
    } else {
        Info ('host pid=' + $SvcHostPid + ' not visible to Get-Process')
    }
    $kids = @(Get-CimInstance -ClassName Win32_Process -Filter ('ParentProcessId=' + $SvcHostPid) -ErrorAction SilentlyContinue)
    Info ('childCount=' + $kids.Count)
    foreach ($k in $kids) {
        Info ('  child pid=' + $k.ProcessId + ' name=' + $k.Name + ' start=' + (FmtDate $k.CreationDate) + ' cmd=' + (SafeStr (Flat ([string]$k.CommandLine) 200)))
    }
} else {
    Info 'no host pid -- skipping child enumeration'
}
$pyAll = @(Get-CimInstance -ClassName Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue)
Info ('pythonProcCount=' + $pyAll.Count)
foreach ($p in $pyAll) {
    $cl = [string]$p.CommandLine
    if ($cl -match 'uvicorn' -or $cl -match 'main:app') {
        Info ('  APP pid=' + $p.ProcessId + ' ppid=' + $p.ParentProcessId + ' start=' + (FmtDate $p.CreationDate) + ' cmd=' + (SafeStr (Flat $cl 220)))
    }
}

# ---------------------------------------------------------------- 4
Step '[4/9] Service Control Manager events (last 3 days, this service only)'
$scm = EvList @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-Service Control Manager'; StartTime = $Back }
$esc = [regex]::Escape($SvcName)
$mine = @($scm | Where-Object { ([string]$_.Message) -match $esc })
Info ('scmEventsLast3d=' + $scm.Count + ' matchingThisService=' + $mine.Count)
Info 'id key: 7036=entered running/stopped  7031=terminated unexpectedly, will restart  7034=terminated unexpectedly  7039/7040=start type changed  7045=service installed'
$saw7031 = 0; $saw7034 = 0; $saw7036 = 0
foreach ($e in @($mine | Sort-Object TimeCreated | Select-Object -First 30)) {
    $id = [int]$e.Id
    if ($id -eq 7031) { $saw7031++ }
    if ($id -eq 7034) { $saw7034++ }
    if ($id -eq 7036) { $saw7036++ }
    Info ('  ' + (FmtDate $e.TimeCreated) + ' id=' + $id + ' lvl=' + $e.LevelDisplayName + ' ' + (SafeStr (Flat ([string]$e.Message) 220)))
}
Info ('tally in last 3d: 7031=' + $saw7031 + ' 7034=' + $saw7034 + ' 7036=' + $saw7036)
if (($saw7031 + $saw7034) -gt 0) {
    Note ('VERDICT-C: SCM logged 7031/7034 (' + $saw7031 + '/' + $saw7034 + ') => the service TERMINATED UNEXPECTEDLY, i.e. a crash, not a hand restart')
} elseif ($saw7036 -gt 0) {
    Note ('no 7031/7034 in 3d, but ' + $saw7036 + ' x 7036 => clean stop/start transitions => cause B (someone or something restarted it deliberately)')
} else {
    Note 'no SCM events for this service in the last 3 days -- restart predates the lookback or SCM logging is off'
}

# ---------------------------------------------------------------- 5
Step '[5/9] shutdown / reboot / kernel-power events (last 3 days)'
foreach ($id in @(41, 1074, 6005, 6006, 6008, 109)) {
    $ev = EvList @{ LogName = 'System'; Id = $id; StartTime = $Back }
    Info ('id=' + $id + ' count=' + $ev.Count + '  ' + $IdMeaning[$id])
    foreach ($e in @($ev | Sort-Object TimeCreated | Select-Object -First 10)) {
        $line = (FmtDate $e.TimeCreated) + ' src=' + $e.ProviderName + ' ' + (SafeStr (Flat ([string]$e.Message) 260))
        Info ('    ' + $line)
        if ($id -eq 1074) { Note ('User32 1074 at ' + (FmtDate $e.TimeCreated) + ' -- initiator text above') }
        if ($id -eq 41) { Note ('Kernel-Power 41 at ' + (FmtDate $e.TimeCreated) + ' => unclean stop') }
        if ($id -eq 6008) { Note ('EventLog 6008 at ' + (FmtDate $e.TimeCreated) + ' => previous shutdown was unexpected') }
    }
}

# ---------------------------------------------------------------- 6
Step '[6/9] nssm Parameters (WHITELISTED value names only -- AppEnvironmentExtra is never read)'
if (Test-Path -LiteralPath $RegPath) {
    $item = Get-Item -LiteralPath $RegPath
    $names = @($item.Property)
    Info ('valueNamesPresent=' + ($names -join ','))
    Info ('hasAppEnvironmentExtra=' + ($names -contains 'AppEnvironmentExtra') + '  (presence only; the value is NEVER read or printed)')
    foreach ($n in $Whitelist) {
        if ($names -notcontains $n) { Info ($n + ' = <absent>'); continue }
        $v = $null
        try { $v = $item.GetValue($n) } catch { $v = $null }
        if ($null -eq $v) { Info ($n + ' = <null>'); continue }
        if ($v -is [Array]) {
            $flatArr = @()
            foreach ($x in $v) { $flatArr += (SafeStr (Flat ([string]$x) 200)) }
            Info ($n + ' [multi] = ' + ($flatArr -join ' ;; '))
        } else {
            Info ($n + ' = ' + (SafeStr (Flat ([string]$v) 240)))
        }
    }
    $ax = ''
    try { $ax = [string]($item.GetValue('AppExit') -join ',') } catch { $ax = '' }
    $ard = ''
    try { $ard = [string]($item.GetValue('AppRestartDelay')) } catch { $ard = '' }
    if ($ax -match '(?i)restart') {
        Note ('nssm AppExit contains Restart (AppExit="' + (SafeStr $ax) + '", AppRestartDelay="' + $ard + '") => nssm AUTO-RELAUNCHES the app after any exit, so a pid drift needs no external actor')
    } else {
        Note ('nssm AppExit="' + (SafeStr $ax) + '" AppRestartDelay="' + $ard + '" => no auto-relaunch configured; a restart needed an external actor')
    }
} else {
    Info ('registry path not found: ' + $RegPath)
    Note 'nssm Parameters key not found -- cannot confirm auto-restart policy'
}

# ---------------------------------------------------------------- 7
Step '[7/9] nssm application log tails (masked, last 16 KB of each)'
$logOut = ''
$logErr = ''
if (Test-Path -LiteralPath $RegPath) {
    $it2 = Get-Item -LiteralPath $RegPath
    $nm2 = @($it2.Property)
    if ($nm2 -contains 'AppStdout') { try { $logOut = [string]($it2.GetValue('AppStdout')) } catch { $logOut = '' } }
    if ($nm2 -contains 'AppStderr') { try { $logErr = [string]($it2.GetValue('AppStderr')) } catch { $logErr = '' } }
}
Info '--- AppStdout ---'
TailMasked $logOut 16384 20
Info '--- AppStderr ---'
TailMasked $logErr 16384 20

# ---------------------------------------------------------------- 8
Step '[8/9] Critical/Error/Warning events inside the window (System + Application)'
foreach ($lg in @('System', 'Application')) {
    $ev = EvList @{ LogName = $lg; Level = @(1, 2, 3); StartTime = $WinStart; EndTime = $WinEnd }
    Info ('log=' + $lg + ' warnErrCritInWindow=' + $ev.Count)
    foreach ($e in @($ev | Sort-Object TimeCreated | Select-Object -First 25)) {
        Info ('  ' + (FmtDate $e.TimeCreated) + ' id=' + $e.Id + ' src=' + $e.ProviderName + ' lvl=' + $e.LevelDisplayName + ' ' + (SafeStr (Flat ([string]$e.Message) 200)))
        $pid2 = [int]$e.Id
        if ($pid2 -eq 1000) { Note ('Application Error (id 1000) at ' + (FmtDate $e.TimeCreated) + ' => a process CRASHED -- see text above for the faulting module') }
        if ($pid2 -eq 1001) { Note ('Windows Error Reporting (id 1001) at ' + (FmtDate $e.TimeCreated) + ' => crash report filed') }
        if ($pid2 -eq 1026) { Note ('.NET Runtime (id 1026) at ' + (FmtDate $e.TimeCreated) + ' => unhandled .NET exception') }
        if ($pid2 -eq 2004) { Note ('Resource-Exhaustion-Detector (id 2004) at ' + (FmtDate $e.TimeCreated) + ' => memory exhaustion (OOM)') }
    }
}

# ---------------------------------------------------------------- 9
Step '[9/9] .env integrity + leftover temp files from the de-dup rehearsal'
if (FileLine $EnvPath 'ENV') {
    $cur = (Get-FileHash -Algorithm SHA256 -LiteralPath $EnvPath).Hash
    Info ('envMatchesDedupResult=' + ([string]$cur -ceq $WantSha) + '  (want ' + $WantSha.Substring(0, 16) + '...)')
    if ([string]$cur -cne $WantSha) {
        Note ('.env sha256 is NOT the post-dedup value => something touched the file after 04:58:46 -- investigate separately')
    } else {
        Note '.env is byte-identical to the post-dedup state => the restart did NOT come with a config edit'
    }
}
[void](FileLine $BakPath 'BAK')
Info ('--- leftovers under ' + $TempDir + ' (trae_* only; content never read) ---')
$tmp = @(Get-ChildItem -LiteralPath $TempDir -Filter 'trae_*' -File -ErrorAction SilentlyContinue)
Info ('leftoverCount=' + $tmp.Count)
foreach ($t in $tmp) {
    Info ('  ' + $t.Name + ' bytes=' + $t.Length + ' lastWrite=' + (FmtDate $t.LastWriteTime))
    if ($t.Name -eq 'trae_dedup_scratch_8147.env') {
        Note ('SENSITIVE LEFTOVER PRESENT: ' + $TempDir + '\' + $t.Name + ' (' + $t.Length + ' bytes) is a byte-identical copy of .env from the mandatory rehearsal step -- it holds every plaintext credential and should be deleted (needs your go-ahead)')
    }
}
Info '--- files under C:\backend modified inside the window ---'
$bdir = @(Get-ChildItem -LiteralPath 'C:\backend' -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -ge $WinStart -and $_.LastWriteTime -le $WinEnd })
Info ('backendFilesTouchedInWindow=' + $bdir.Count)
foreach ($f in $bdir) { Info ('  ' + $f.Name + ' bytes=' + $f.Length + ' lastWrite=' + (FmtDate $f.LastWriteTime)) }

# ---------------------------------------------------------------- summary
Step 'SUMMARY (collected findings)'
if ($Findings.Count -eq 0) { Info '(none)' } else { $i = 0; foreach ($f in $Findings) { $i++; Info ($i.ToString() + '. ' + $f) } }
Info 'reminder: EventId is authoritative; localised Message text may be mojibake over the wire'

Write-Host 'REBOOT8147-DONE'
