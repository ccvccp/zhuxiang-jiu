# READ-ONLY follow-up probe SCM8147.
#
# Question: WHO issued the SCM stop+start of service backend8147 on 8.147.66.237
# at exactly 2026-11-11 04:58:06 ?
#
# What the previous probe (REBOOT8147, t-wl072q9korvxedc) already settled:
#   * whole-machine reboot  RULED OUT  (LastBootUpTime 2026-09-23, uptime 1162.54 h,
#     Kernel-Power 41 / User32 1074 / 6005 / 6006 / 6008 / 109 all returned 0)
#   * crash / OOM           RULED OUT  (0 Critical+Error+Warning in System and Application
#     inside 03:50-05:30; freePhysMB 5352/8046; no traceback at the tail of AppStderr)
#   * nssm self-relaunch    RULED OUT  (the nssm HOST pid itself changed 1756 -> 2764, and
#     host + conhost + python all share CreationDate 04:58:06; an app-level relaunch would
#     keep the host pid and only replace the python child)
#   * the .env de-dup script is NOT the cause: it started at 04:58:46, 40 s AFTER the restart
#   => a service-level stop+start ordered through the SCM. Initiator unknown. That is the
#      ONLY remaining gap, and this probe exists to close it.
#
# Why the previous probe reported "scmEventsLast3d=0": that query was
#   Get-WinEvent -FilterHashtable @{ LogName='System';
#       ProviderName='Microsoft-Windows-Service Control Manager'; StartTime=$Back }
#       -ErrorAction SilentlyContinue
# and it threw "The parameter is incorrect". SilentlyContinue turned the throw into an empty
# pipeline, so the script printed a confident 0. THIS PROBE NEVER DOES THAT: every event query
# runs with -ErrorAction Stop inside try/catch and a failed query prints QUERY-FAILED and is
# reported as UNKNOWN, never as 0 (fail-closed, security hard rules section 2.3).
#
# Two independent technical paths are used on purpose, so a single broken API cannot fake a
# negative: (a) Get-WinEvent -FilterHashtable with ONE EventId per call, no ProviderName at
# all -- this is the exact shape that already worked in steps 5 and 8 of REBOOT8147;
# (b) wevtutil qe with an XPath query, which goes through a different event-log code path.
#
# THIS SCRIPT WRITES NOTHING: no file, no registry value, no service state change, no delete,
# no scheduled-task change. wevtutil qe and sc.exe qc/qfailure are query-only verbs.
#
# Disclosure discipline: AppEnvironmentExtra and every .env value stay unread. Free text is
# masked; anything still credential-shaped degrades to len + sha256[:16]. EventId and
# RecordId are authoritative -- localised zh-CN Message text can be mojibake on the wire, so
# no conclusion is ever drawn from wording alone. All lists are capped (cloud assistant
# truncates Output).

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$SvcName  = 'backend8147'
$Back     = (Get-Date).AddDays(-3)
$WinLo    = [datetime]'2026-11-11 04:40:00'
$WinHi    = [datetime]'2026-11-11 05:15:00'
$Restart  = [datetime]'2026-11-11 04:58:06'
$ScmIds   = @(7031, 7034, 7035, 7036, 7039, 7040, 7043, 7045)
$GrepRoots = @('C:\release', 'C:\nginx', 'C:\backend', 'C:\scripts')
$Findings = New-Object System.Collections.ArrayList
$script:EvErr = ''

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Note($m) { [void]$Findings.Add([string]$m); Write-Host ('    * ' + $m) }

function FmtDate($d) {
    if ($null -eq $d) { return '<null>' }
    try { return ([datetime]$d).ToString('yyyy-MM-dd HH:mm:ss') } catch { return '<unparseable>' }
}

function ShaBytes([byte[]]$b) {
    return (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))) -replace '-', '')
}

function Sha16([string]$s) { return (ShaBytes ([Text.Encoding]::UTF8.GetBytes([string]$s))).Substring(0, 16) }

function Mask([string]$s) {
    $r = [string]$s
    $r = [regex]::Replace($r, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|accesskeysecret|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
    $r = [regex]::Replace($r, '\b[0-9a-fA-F]{32,}\b', '<HEX>')
    return $r
}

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

# fail-closed event query: a throw is REPORTED, never swallowed into a zero count.
# $script:EvErr is '' on success and carries the reason on failure.
function EvTry([hashtable]$filter, [string]$label) {
    $script:EvErr = ''
    try {
        return @(Get-WinEvent -FilterHashtable $filter -ErrorAction Stop | Where-Object { $_ })
    } catch {
        $script:EvErr = (Flat ([string]$_.Exception.Message) 160)
        Info ('    QUERY-FAILED [' + $label + '] :: ' + $script:EvErr + '  => UNKNOWN, not 0')
        return @()
    }
}

# is the count from EvTry meaningful, or did the query die?
function Verdict([int]$n, [string]$label) {
    if ($script:EvErr -ne '') { return ($label + '=UNKNOWN(query failed)') }
    return ($label + '=' + $n)
}

# can this log even still hold records from $Restart, or did it wrap around?
function LogFacts([string]$name) {
    try {
        $l = @(Get-WinEvent -ListLog $name -ErrorAction Stop)
    } catch {
        Info ('  log=' + $name + ' UNAVAILABLE :: ' + (Flat ([string]$_.Exception.Message) 120))
        return $false
    }
    if ($l.Count -lt 1) { Info ('  log=' + $name + ' UNAVAILABLE (no rows)'); return $false }
    $x = $l[0]
    $old = $null
    try { $old = $x.OldestRecord } catch { $old = $null }
    $covers = 'n/a'
    if ($null -ne $old) { try { $covers = ([datetime]$old -le $Restart) } catch { $covers = 'n/a' } }
    Info ('  log=' + $name + ' enabled=' + $x.IsEnabled + ' records=' + $x.RecordCount + ' oldest=' + (FmtDate $old) + ' coversRestart=' + $covers + ' sizeKB=' + [math]::Round($x.FileSize / 1024, 0) + ' maxKB=' + [math]::Round($x.MaximumSizeInBytes / 1024, 0))
    if ($covers -eq $false) {
        Note ('log ' + $name + ' has WRAPPED: its oldest record (' + (FmtDate $old) + ') is newer than the restart, so a 0 count there proves nothing')
    }
    return $true
}

Write-Host ('probe=SCM8147 target=' + $SvcName + ' mode=READ-ONLY')
Write-Host ('restartMoment=' + (FmtDate $Restart) + ' windowLo=' + (FmtDate $WinLo) + ' windowHi=' + (FmtDate $WinHi))
Write-Host ('now=' + (FmtDate (Get-Date)) + ' lookbackStart=' + (FmtDate $Back))

# ---------------------------------------------------------------- 1
Step '[1/7] log retention -- can these logs still see 04:58:06 at all?'
foreach ($lg in @('System', 'Application', 'Security', 'Microsoft-Windows-TaskScheduler/Operational', 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational')) {
    [void](LogFacts $lg)
}

# ---------------------------------------------------------------- 2
Step '[2/7] SCM events, ONE EventId per query, NO ProviderName (path a)'
Info 'id key: 7036=entered running/stopped  7035=control request sent  7031=terminated unexpectedly+will restart'
Info '        7034=terminated unexpectedly  7039=start delayed  7040=start type changed  7043=did not shut down properly  7045=service installed'
$esc = [regex]::Escape($SvcName)
$scmUnknown = 0
$mineAll = New-Object System.Collections.ArrayList
foreach ($id in $ScmIds) {
    $ev = EvTry @{ LogName = 'System'; Id = $id; StartTime = $Back } 'id=' + $id
    $n = $ev.Count
    if ($script:EvErr -ne '') { $scmUnknown++ }
    $mine = @($ev | Where-Object { ([string]$_.Message) -match $esc })
    foreach ($e in $mine) { [void]$mineAll.Add($e) }
    Info ('  ' + (Verdict $n ('id=' + $id + ' total3d')) + ' matchingThisService=' + $mine.Count)
}
Info ('--- every SCM event naming ' + $SvcName + ' in the last 3 days, oldest first ---')
foreach ($e in @($mineAll | Sort-Object TimeCreated | Select-Object -First 30)) {
    Info ('  ' + (FmtDate $e.TimeCreated) + ' id=' + $e.Id + ' recordId=' + $e.RecordId + ' lvl=' + $e.LevelDisplayName + ' src=' + $e.ProviderName)
    Info ('      ' + (SafeStr (Flat ([string]$e.Message) 240)))
}
if ($mineAll.Count -eq 0) {
    if ($scmUnknown -gt 0) {
        Note ($scmUnknown + ' of ' + $ScmIds.Count + ' SCM queries FAILED => initiator still UNKNOWN; path (b) below must decide')
    } else {
        Note 'no SCM event names this service in 3 days and all queries succeeded => SCM transition logging is effectively absent on this box'
    }
}

# ---------------------------------------------------------------- 3
Step '[3/7] wevtutil XPath cross-check (path b, different code path)'
$xq = "*[System[(EventID=7031 or EventID=7034 or EventID=7035 or EventID=7036 or EventID=7039 or EventID=7040 or EventID=7043 or EventID=7045)]]"
# splatted array so each element reaches wevtutil as its own argument (PS quotes the one with
# spaces); 7035 is the money event -- its text names the account that sent the stop control.
$wtArgs = @('qe', 'System', ('/q:' + $xq), '/c:300', '/rd:true', '/f:text')
$wt = $null
try {
    $wt = @(wevtutil @wtArgs 2>&1)
    Info ('wevtutil exit=' + $LASTEXITCODE + ' lines=' + $wt.Count)
} catch {
    Info ('wevtutil FAILED :: ' + (Flat ([string]$_.Exception.Message) 160))
}
$hitRows = New-Object System.Collections.ArrayList
if ($null -ne $wt) {
    foreach ($ln in $wt) {
        $s = [string]$ln
        if ($s -match $esc) { [void]$hitRows.Add($s) }
    }
    Info ('lines naming ' + $SvcName + '=' + $hitRows.Count)
    foreach ($s in @($hitRows | Select-Object -First 40)) { Info ('  | ' + (SafeStr (Flat $s 220))) }
    # also surface every 7031/7034 line regardless of service name: an unexpected
    # termination anywhere near 04:58 would be a lead even if the text is mangled.
    $sev = @($wt | Where-Object { ([string]$_) -match 'Event\[ID=70(31|34|43)\]' -or ([string]$_) -match '^70(31|34|43)' })
    Info ('lines with EventID 7031/7034/7043 (any service)=' + $sev.Count)
    foreach ($s in @($sev | Select-Object -First 15)) { Info ('  ! ' + (SafeStr (Flat $s 200))) }
}
if ($null -ne $wt -and $wt.Count -gt 0 -and $hitRows.Count -gt 0) {
    Note 'wevtutil DID find SCM events for this service => the FilterHashtable path was the broken one, and the event text above names the transition'
}

# ---------------------------------------------------------------- 4
Step '[4/7] service recovery policy + config (query-only sc.exe verbs)'
foreach ($v in @('qc', 'qfailure')) {
    try {
        $o = @(sc.exe $v $SvcName 2>&1)
        Info ('--- sc.exe ' + $v + ' ' + $SvcName + ' ---')
        foreach ($s in @($o | Select-Object -First 22)) { Info ('  ' + (SafeStr (Flat ([string]$s) 200))) }
    } catch { Info ('sc.exe ' + $v + ' FAILED :: ' + (Flat ([string]$_.Exception.Message) 140)) }
}
$rp = 'HKLM:\SYSTEM\CurrentControlSet\Services\' + $SvcName
try {
    $k = Get-Item -LiteralPath $rp -ErrorAction Stop
    $names = @($k.GetValueNames())
    Info ('svc reg values present: ' + ($names -join ','))
    Info ('FailureActions present=' + ($names -contains 'FailureActions') + '  (if true, SCM itself may auto-restart after a failure)')
} catch { Info ('svc reg read FAILED :: ' + (Flat ([string]$_.Exception.Message) 140)) }

# ---------------------------------------------------------------- 5
Step '[5/7] interactive sessions around 04:58:06 -- was a human logged in?'
foreach ($pair in @(
        @{ L = 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational'; I = @(21, 22, 23, 24, 25) },
        @{ L = 'Security'; I = @(4624, 4634, 4647, 4672, 4778, 4779) },
        @{ L = 'Microsoft-Windows-Winlogon/Operational'; I = @(1, 2) }
    )) {
    foreach ($id in $pair.I) {
        $ev = EvTry @{ LogName = $pair.L; Id = $id; StartTime = $WinLo; EndTime = $WinHi } ($pair.L + ' id=' + $id)
        if ($ev.Count -gt 0) {
            Info ('  ' + (Verdict $ev.Count ($pair.L + ' id=' + $id + ' inWindow')))
            foreach ($e in @($ev | Sort-Object TimeCreated | Select-Object -First 8)) {
                Info ('    ' + (FmtDate $e.TimeCreated) + ' ' + (SafeStr (Flat ([string]$e.Message) 200)))
            }
        }
    }
    # a whole-log sweep for the window: catches ids we did not think to enumerate
    $any = EvTry @{ LogName = $pair.L; StartTime = $WinLo; EndTime = $WinHi } ($pair.L + ' anyId')
    Info ('  ' + (Verdict $any.Count ($pair.L + ' ANY events inWindow')))
    foreach ($e in @($any | Sort-Object TimeCreated | Select-Object -First 12)) {
        Info ('    ' + (FmtDate $e.TimeCreated) + ' id=' + $e.Id + ' src=' + $e.ProviderName + ' ' + (SafeStr (Flat ([string]$e.Message) 160)))
    }
}

# ---------------------------------------------------------------- 6
Step '[6/7] scheduled tasks -- is there a watchdog that restarts this service?'
$ts = EvTry @{ LogName = 'Microsoft-Windows-TaskScheduler/Operational'; StartTime = $WinLo; EndTime = $WinHi } 'tasksched inWindow'
Info ('  ' + (Verdict $ts.Count 'taskScheduler events inWindow'))
foreach ($e in @($ts | Sort-Object TimeCreated | Select-Object -First 20)) {
    Info ('    ' + (FmtDate $e.TimeCreated) + ' id=' + $e.Id + ' ' + (SafeStr (Flat ([string]$e.Message) 180)))
}
try {
    $tasks = @(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.State -ne 'Disabled' })
    Info ('  enabledScheduledTasks=' + $tasks.Count)
    $sus = New-Object System.Collections.ArrayList
    foreach ($t in $tasks) {
        foreach ($a in @($t.Actions)) {
            $blob = (([string]$a.Execute) + ' ' + ([string]$a.Arguments))
            if ($blob -match '(?i)(nssm|backend8147|restart-service|stop-service|start-service|sc\.exe|net\.exe|uvicorn)') {
                [void]$sus.Add($t)
                Info ('    SUSPECT task=' + $t.TaskPath + $t.TaskName + ' state=' + $t.State)
                Info ('        exec=' + (SafeStr (Flat ([string]$a.Execute) 140)) + ' args=' + (SafeStr (Flat ([string]$a.Arguments) 200)))
                foreach ($tr in @($t.Triggers)) { Info ('        trigger=' + $tr.CimClass.CimClassName + ' enabled=' + $tr.Enabled) }
            }
        }
    }
    if ($sus.Count -eq 0) { Note 'no enabled scheduled task references nssm/backend8147/service-control verbs => a task watchdog is ruled out' }
} catch { Info ('  Get-ScheduledTask FAILED :: ' + (Flat ([string]$_.Exception.Message) 160)) }

# ---------------------------------------------------------------- 7
Step '[7/7] on-box restart actors: aliyun assist records + scripts that mention the service'
foreach ($root in @('C:\ProgramData\aliyun', 'C:\Program Files\aliyun')) {
    if (-not (Test-Path -LiteralPath $root)) { Info ('  ' + $root + ' MISSING'); continue }
    # -Depth 3 caps the walk; extension filtered in the pipeline because -Include is unreliable
    # when combined with -LiteralPath (it silently matches nothing on some PS 5.1 builds).
    $logs = @(Get-ChildItem -LiteralPath $root -Recurse -Depth 3 -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -match '(?i)^\.(log|txt)$' } |
        Where-Object { $_.LastWriteTime -ge (Get-Date).AddDays(-1) } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 12)
    Info ('  ' + $root + ' recent log files=' + $logs.Count)
    foreach ($f in $logs) {
        Info ('    ' + $f.FullName + ' bytes=' + $f.Length + ' lastWrite=' + (FmtDate $f.LastWriteTime))
        $rows = @()
        try { $rows = @(Get-Content -LiteralPath $f.FullName -Tail 4000 -ErrorAction Stop) } catch { continue }
        $m = @($rows | Where-Object { ([string]$_) -match '(?i)(backend8147|restart-service|stop-service|start-service|nssm|sc stop|sc start|net stop|net start)' })
        Info ('      matching lines=' + $m.Count)
        foreach ($s in @($m | Select-Object -Last 15)) { Info ('      | ' + (SafeStr (Flat ([string]$s) 220))) }
    }
}
foreach ($root in $GrepRoots) {
    if (-not (Test-Path -LiteralPath $root)) { Info ('  ' + $root + ' MISSING'); continue }
    $files = @(Get-ChildItem -LiteralPath $root -Recurse -Depth 3 -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -match '(?i)^\.(ps1|bat|cmd|vbs)$' } |
        Select-Object -First 400)
    Info ('  ' + $root + ' script files scanned=' + $files.Count)
    foreach ($f in $files) {
        $rows = @()
        try { $rows = @(Get-Content -LiteralPath $f.FullName -ErrorAction Stop) } catch { continue }
        $m = @($rows | Where-Object { ([string]$_) -match '(?i)(backend8147|restart-service|stop-service|start-service|nssm (restart|stop|start)|sc (stop|start)|net (stop|start))' })
        if ($m.Count -gt 0) {
            Info ('    HIT ' + $f.FullName + ' bytes=' + $f.Length + ' lastWrite=' + (FmtDate $f.LastWriteTime) + ' hits=' + $m.Count)
            foreach ($s in @($m | Select-Object -First 8)) { Info ('        ' + (SafeStr (Flat ([string]$s) 200))) }
        }
    }
}

# ---------------------------------------------------------------- summary
Write-Host ''
Write-Host '--- SUMMARY (repeated at the end because Output may be truncated) ---'
foreach ($f in $Findings) { Write-Host ('  * ' + $f) }
Write-Host 'reminder: EventId / RecordId are authoritative; localised Message text may be mojibake on the wire'
Write-Host 'reminder: a QUERY-FAILED line means UNKNOWN, never "no events"'
Write-Host 'SCM8147-DONE'
