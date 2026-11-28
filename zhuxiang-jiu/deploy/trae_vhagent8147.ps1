# td12 READ-ONLY probe on 8.147.66.237 (zyjiu.com): reopen the backend8147 restart attribution.
# Sentinel: VHAGENT8147-DONE
#
# WHY THIS EXISTS. td6 concluded "scheduled-task watchdog = EXCLUDED" by grepping task definitions
# with a regex that only matched service-control shapes (sc / nssm / Restart-Service). That regex is
# too narrow to earn the exclusion: the task \voice-health-agent runs
# `python C:\backend\scripts\voice_health_agent.py`, and a task-level regex CANNOT SEE INSIDE THE
# .py. So the watchdog was excluded without ever being examined. It matters because the task's run
# anchor :x8:01 sits exactly 5 seconds before BOTH observed backend8147 restarts (04:58:06 and
# 09:18:06). The same 5-second offset on two independent occasions is a signal, not a coincidence.
# td6 also read lastResult=2 as "ERROR_FILE_NOT_FOUND" without checking whether the file exists --
# 2 is equally an exit code the Python script itself can return.
#
# SCOPE: STRICTLY READ-ONLY. Test-Path / Get-Item / Get-Content / Get-FileHash / Get-ScheduledTask /
# Get-ScheduledTaskInfo / Get-WinEvent / Get-Service / Get-CimInstance / registry GetValue.
# It writes nothing, starts nothing, stops nothing, kills nothing, and changes no task, service,
# file or registry key. The user has NOT authorized modifying voice_health_agent.py; this script
# never opens it for write and does not even dump it -- see [3/7].
#
# OUTPUT DISCIPLINE.
#  - Pure ASCII on the wire. zh-CN event messages (and possibly zh-CN source comments) are
#    non-ASCII, so every string goes through Esc(), which emits \uXXXX for anything outside
#    printable ASCII. Nothing here matches on CJK literals (the class-28 mistake).
#  - The .py is production code and may carry secrets, so [3/7] returns ONLY lines matching
#    restart-capable call shapes, truncated, plus a line count and sha256. No full dump.
#  - Every list is capped; a cap hit prints "CAP-HIT" so a truncated list is never mistaken for a
#    complete one. A query that throws prints "UNKNOWN", never a silent empty (fail-closed).
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

$Task     = 'voice-health-agent'
$TaskPath = '\'
$Py       = 'C:\backend\scripts\voice_health_agent.py'
$PyDir    = 'C:\backend\scripts'
$Svc      = 'backend8147'
$Svcs     = @('backend8147', 'nginx8147', 'redis8147')

$CapPy    = 60
$CapTaskA = 40
$CapTaskB = 40
$CapEv    = 120

function Esc([string]$s) {
    if ($null -eq $s) { return '' }
    $sb = New-Object Text.StringBuilder
    foreach ($ch in $s.ToCharArray()) {
        $code = [int]$ch
        if ($code -ge 32 -and $code -le 126) { [void]$sb.Append($ch) }
        else { [void]$sb.Append('\u' + $code.ToString('x4')) }
    }
    return $sb.ToString()
}

function Cut([string]$s, [int]$n) {
    if ($null -eq $s) { return '' }
    $s = $s -replace "`r`n", ' | ' -replace "`n", ' | ' -replace "`r", ' | '
    if ($s.Length -le $n) { return $s }
    return $s.Substring(0, $n) + '..[TRUNC]'
}

function HexOf([byte[]]$b) {
    return (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))) -replace '-', '')
}

function Ts([datetime]$d) { return $d.ToString('yyyy-MM-dd HH:mm:ss') }

Write-Host 'VHAGENT8147-START'

Write-Host ''
Write-Host '=== [1/7] clock + identity (anchors every timestamp below) ==='
try {
    $now = Get-Date
    $off = $now.Offset
    Write-Host ('localNow=' + (Ts $now) + ' utcNow=' + (Ts $now.ToUniversalTime()) + ' utcOffsetHours=' + $off.TotalHours)
    Write-Host ('host=' + $env:COMPUTERNAME + ' user=' + $env:USERNAME)
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    Write-Host ('osCaption=' + (Esc (Cut $os.Caption 80)) + ' installType=' + (Esc (Cut (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -Name InstallationType -ErrorAction SilentlyContinue).InstallationType 40)))
    Write-Host ('lastBoot=' + (Ts $os.LastBootUpTime))
} catch {
    Write-Host ('UNKNOWN clock/identity: ' + (Esc (Cut $_.Exception.Message 200)))
}

Write-Host ''
Write-Host '=== [2/7] does the .py exist, and does `python` resolve in a service context? ==='
$pyExists = $false
try {
    if (Test-Path -LiteralPath $Py) {
        $pyExists = $true
        $fi = Get-Item -LiteralPath $Py -Force
        $bytes = [IO.File]::ReadAllBytes($Py)
        Write-Host ('pyExists=True path=' + $Py)
        Write-Host ('pyBytes=' + $bytes.Length + ' pySha256=' + (HexOf $bytes))
        Write-Host ('pyLastWrite=' + (Ts $fi.LastWriteTime) + ' pyCreation=' + (Ts $fi.CreationTime) + ' pyLastAccess=' + (Ts $fi.LastAccessTime))
    } else {
        Write-Host ('pyExists=False path=' + $Py)
        Write-Host '  ==> task lastResult=2 IS consistent with ERROR_FILE_NOT_FOUND (but not proven; see [3/7] and [7/7])'
    }
} catch {
    Write-Host ('UNKNOWN py metadata: ' + (Esc (Cut $_.Exception.Message 200)))
}

try {
    if (Test-Path -LiteralPath $PyDir) {
        Write-Host ('pyDir=' + $PyDir + ' entries:')
        $n = 0
        foreach ($f in (Get-ChildItem -LiteralPath $PyDir -Force -ErrorAction SilentlyContinue | Sort-Object Name)) {
            $n++
            if ($n -gt $CapPy) { Write-Host ('  CAP-HIT dir listing truncated at ' + $CapPy); break }
            if ($f.PSIsContainer) {
                Write-Host ('  dir =' + (Esc $f.Name))
            } else {
                Write-Host ('  file=' + (Esc $f.Name) + ' bytes=' + $f.Length + ' mtime=' + (Ts $f.LastWriteTime))
            }
        }
        Write-Host ('pyDirEntryCount=' + $n)
    } else {
        Write-Host ('pyDirExists=False ' + $PyDir)
    }
} catch {
    Write-Host ('UNKNOWN pyDir listing: ' + (Esc (Cut $_.Exception.Message 200)))
}

# `python` on the task's command line is a BARE name. In a scheduled task running as LocalSystem in
# session 0 the PATH is not the interactive user's PATH, so "python resolves for me" proves nothing.
# Enumerate the concrete candidates instead of assuming.
try {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { Write-Host ('getCommandPython=' + (Esc $cmd.Source)) } else { Write-Host 'getCommandPython=NONE (in THIS session PATH)' }
    $cmd2 = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd2) { Write-Host ('getCommandPy=' + (Esc $cmd2.Source)) } else { Write-Host 'getCommandPy=NONE' }
    foreach ($cand in @('C:\Python313\python.exe','C:\Python312\python.exe','C:\Python311\python.exe','C:\Python310\python.exe','C:\Python39\python.exe','C:\Program Files\Python313\python.exe','C:\Program Files\Python312\python.exe','C:\Program Files\Python311\python.exe','C:\backend\venv\Scripts\python.exe','C:\backend\.venv\Scripts\python.exe','C:\release\venv\Scripts\python.exe')) {
        if (Test-Path -LiteralPath $cand) { Write-Host ('pythonCandidate=FOUND ' + $cand) }
    }
    $machPath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    Write-Host ('machinePathHasPython=' + ($machPath -match '(?i)python'))
    Write-Host ('machinePath=' + (Esc (Cut $machPath 400)))
} catch {
    Write-Host ('UNKNOWN python resolution: ' + (Esc (Cut $_.Exception.Message 200)))
}

Write-Host ''
Write-Host '=== [3/7] .py content scan: can this script restart a service? (matched lines ONLY, no dump) ==='
# The whole point of td12. A restart-capable script must call one of: the SCM API (via pywin32 or
# ctypes), sc.exe/nssm.exe as a child process, the Windows service control HTTP/RPC surface, or it
# must kill/relaunch the backend process directly. Scan for all of those shapes plus the transport
# a health agent would use to reach the backend, and report hits with line numbers.
if ($pyExists) {
    try {
        $raw = [IO.File]::ReadAllBytes($Py)
        $text = [Text.Encoding]::UTF8.GetString($raw)
        $lines = $text -split "`r`n|`n|`r"
        Write-Host ('pyLineCount=' + $lines.Count)
        $pats = @(
            'nssm',
            '\bsc\.exe\b',
            '(?i)\bsc\s+(start|stop|config|delete|query)\b',
            'OpenSCManager', 'StartService', 'ControlService', 'ChangeServiceConfig', 'QueryServiceStatus',
            'win32service', 'win32serviceutil', 'win32event', 'pywintypes',
            'subprocess', 'os\.system', 'os\.popen', 'Popen', 'call\(', 'check_output', 'check_call',
            'taskkill', 'Stop-Process', 'Start-Process', 'Restart-Service', 'Start-Service', 'Stop-Service',
            '(?i)net\s+(start|stop)\b',
            'ctypes', 'windll',
            'backend8147', '8147',
            '(?i)restart', '(?i)reboot', '(?i)reload', '(?i)\bkill\b',
            'requests\.', 'urllib', 'httpx', 'aiohttp', 'socket',
            '(?i)health', '(?i)watchdog', '(?i)daemon'
        )
        $hits = 0
        $byPat = @{}
        for ($i = 0; $i -lt $lines.Count; $i++) {
            $ln = $lines[$i]
            foreach ($p in $pats) {
                if ($ln -match $p) {
                    if (-not $byPat.ContainsKey($p)) { $byPat[$p] = 0 }
                    $byPat[$p] = $byPat[$p] + 1
                    $hits++
                    if ($hits -le $CapPy) {
                        Write-Host ('  L' + ($i + 1) + ' [' + $p + '] ' + (Esc (Cut $ln.Trim() 220)))
                    }
                    break
                }
            }
        }
        if ($hits -gt $CapPy) { Write-Host ('  CAP-HIT printed ' + $CapPy + ' of ' + $hits + ' matching lines') }
        Write-Host ('pyMatchedLines=' + $hits)
        Write-Host 'pyPatternHistogram (pattern=totalMatchingLines):'
        foreach ($k in ($byPat.Keys | Sort-Object)) { Write-Host ('  ' + $k + ' = ' + $byPat[$k]) }
        # A hard verdict, so this section cannot be read as "probably fine".
        $restartCapable = $false
        foreach ($p in @('nssm','\bsc\.exe\b','OpenSCManager','StartService','ControlService','win32service','win32serviceutil','taskkill','Stop-Process','Restart-Service','Start-Service','Stop-Service','(?i)net\s+(start|stop)\b','windll')) {
            if ($byPat.ContainsKey($p)) { $restartCapable = $true }
        }
        if ($restartCapable) {
            Write-Host 'pyVerdict=RESTART-CAPABLE (matches at least one service-control / process-kill shape)'
        } else {
            Write-Host 'pyVerdict=NO-DIRECT-SERVICE-CONTROL-SHAPE (still not proof of innocence: subprocess+string-built argv would hide it)'
        }
    } catch {
        Write-Host ('UNKNOWN py scan: ' + (Esc (Cut $_.Exception.Message 200)))
    }
} else {
    Write-Host 'pyScan=SKIPPED (file absent)'
}

Write-Host ''
Write-Host '=== [4/7] the task itself: definition, principal, triggers, last result ==='
try {
    $t = Get-ScheduledTask -TaskPath $TaskPath -TaskName $Task -ErrorAction Stop
    Write-Host ('taskFound=True taskPath=' + $t.TaskPath + ' taskName=' + (Esc $t.TaskName) + ' state=' + $t.State)
    Write-Host ('taskId=' + (Esc (Cut $t.TaskName 60)))
    $ai = 0
    foreach ($a in $t.Actions) {
        $ai++
        Write-Host ('  action[' + $ai + '] execute=' + (Esc (Cut $a.Execute 300)) + ' arguments=' + (Esc (Cut $a.Arguments 300)) + ' workDir=' + (Esc (Cut $a.WorkingDirectory 300)))
    }
    Write-Host ('  actionCount=' + $ai)
    if ($t.Principal) {
        Write-Host ('  principal userId=' + (Esc $t.Principal.UserId) + ' logonType=' + $t.Principal.LogonType + ' runLevel=' + $t.Principal.RunLevel + ' groupId=' + (Esc $t.Principal.GroupId))
    }
    $ti = 0
    foreach ($tr in $t.Triggers) {
        $ti++
        Write-Host ('  trigger[' + $ti + '] type=' + $tr.CimClass.CimClassName + ' repetitionInterval=' + (Esc ([string]$tr.Repetition.Interval)) + ' repetitionDuration=' + (Esc ([string]$tr.Repetition.Duration)) + ' enabled=' + $tr.Enabled + ' startBoundary=' + (Esc ([string]$tr.StartBoundary)))
    }
    Write-Host ('  triggerCount=' + $ti)
    if ($t.Settings) {
        Write-Host ('  settings executionTimeLimit=' + (Esc ([string]$t.Settings.ExecutionTimeLimit)) + ' restartCount=' + $t.Settings.RestartCount + ' restartInterval=' + (Esc ([string]$t.Settings.RestartInterval)) + ' multipleInstances=' + $t.Settings.MultipleInstances + ' disallowStartIfOnBatteries=' + $t.Settings.DisallowStartIfOnBatteries)
    }
    $info = Get-ScheduledTaskInfo -InputObject $t -ErrorAction Stop
    Write-Host ('  lastRunTime=' + $(if ($info.LastRunTime) { Ts $info.LastRunTime } else { 'NULL' }) + ' lastTaskResult=' + $info.LastTaskResult + ' (0x' + ('{0:X8}' -f [int]$info.LastTaskResult) + ')')
    Write-Host ('  nextRunTime=' + $(if ($info.NextRunTime) { Ts $info.NextRunTime } else { 'NULL' }) + ' missedRuns=' + $info.NumberOfMissedRuns)
} catch {
    Write-Host ('UNKNOWN Get-ScheduledTask: ' + (Esc (Cut $_.Exception.Message 200)))
    try {
        $x = & schtasks.exe /query /tn ($TaskPath + $Task) /xml 2>&1
        Write-Host ('schtasksXmlExit=' + $LASTEXITCODE)
        Write-Host ('schtasksXml=' + (Esc (Cut ($x -join "`n") 3000)))
    } catch {
        Write-Host ('UNKNOWN schtasks fallback: ' + (Esc (Cut $_.Exception.Message 200)))
    }
}

Write-Host ''
Write-Host '=== [5/7] broad sweep: EVERY task on the box, not just the one we suspect ==='
# td6's mistake was a narrow regex over a narrow set. Enumerate all tasks and classify their actions
# in two tiers so the population is visible: A = can touch a service, B = runs any script at all.
try {
    $all = @(Get-ScheduledTask -ErrorAction Stop)
    Write-Host ('totalTaskCount=' + $all.Count)
    $patA = '(?i)(backend8147|nginx8147|redis8147|nssm|C:\\backend|C:\\release|sc\.exe|\bsc\s+(start|stop|config|delete)\b|Restart-Service|Start-Service|Stop-Service|net\s+(start|stop)\b|taskkill|schtasks)'
    $patB = '(?i)(python|\.py\b|\.ps1\b|\.bat\b|\.cmd\b|\.vbs\b|\.js\b|powershell|cmd\.exe|wscript|cscript)'
    $na = 0; $nb = 0
    foreach ($t in $all) {
        $blob = ''
        foreach ($a in $t.Actions) { $blob += ' ' + [string]$a.Execute + ' ' + [string]$a.Arguments + ' ' + [string]$a.WorkingDirectory }
        $nm = $t.TaskPath + $t.TaskName
        if ($blob -match $patA) {
            $na++
            if ($na -le $CapTaskA) {
                $lt = $null
                try { $lt = (Get-ScheduledTaskInfo -InputObject $t -ErrorAction Stop) } catch { }
                Write-Host ('  TIER-A state=' + $t.State + ' task=' + (Esc $nm))
                Write-Host ('           action=' + (Esc (Cut $blob.Trim() 300)))
                if ($lt) { Write-Host ('           lastRun=' + $(if ($lt.LastRunTime) { Ts $lt.LastRunTime } else { 'NULL' }) + ' lastResult=' + $lt.LastTaskResult + ' nextRun=' + $(if ($lt.NextRunTime) { Ts $lt.NextRunTime } else { 'NULL' })) }
            }
        } elseif ($blob -match $patB) {
            $nb++
            if ($nb -le $CapTaskB) {
                Write-Host ('  TIER-B state=' + $t.State + ' task=' + (Esc $nm) + ' action=' + (Esc (Cut $blob.Trim() 200)))
            }
        }
    }
    Write-Host ('tierACount=' + $na + $(if ($na -gt $CapTaskA) { ' CAP-HIT printed ' + $CapTaskA } else { '' }))
    Write-Host ('tierBCount=' + $nb + $(if ($nb -gt $CapTaskB) { ' CAP-HIT printed ' + $CapTaskB } else { '' }))
} catch {
    Write-Host ('UNKNOWN task sweep: ' + (Esc (Cut $_.Exception.Message 200)))
}

Write-Host ''
Write-Host '=== [6/7] service truth: state, binary, PID start time, nssm restart policy (registry) ==='
foreach ($s in $Svcs) {
    try {
        $svc = Get-Service -Name $s -ErrorAction Stop
        $w = Get-CimInstance Win32_Service -Filter ("Name='" + $s + "'") -ErrorAction SilentlyContinue
        Write-Host ('svc=' + $s + ' status=' + $svc.Status + ' startType=' + $svc.StartType + ' pid=' + $(if ($w) { $w.ProcessId } else { 'UNKNOWN' }))
        if ($w) { Write-Host ('  pathName=' + (Esc (Cut $w.PathName 300)) + ' startName=' + (Esc $w.StartName) + ' delayed=' + $w.DelayedAutoStart) }
        if ($w -and $w.ProcessId) {
            $p = Get-Process -Id $w.ProcessId -ErrorAction SilentlyContinue
            if ($p) {
                Write-Host ('  svcProc=' + $p.ProcessName + ' pid=' + $p.Id + ' startTime=' + (Ts $p.StartTime))
            } else { Write-Host '  svcProc=UNKNOWN (pid not visible to Get-Process)' }
        }
    } catch {
        Write-Host ('UNKNOWN service ' + $s + ': ' + (Esc (Cut $_.Exception.Message 200)))
    }
    # nssm keeps its exit/restart policy in Parameters. AppExit=Restart + AppRestartDelay is a
    # crash-loop explanation that needs NO scheduled task at all -- the competing hypothesis.
    try {
        $kp = 'HKLM:\SYSTEM\CurrentControlSet\Services\' + $s + '\Parameters'
        if (Test-Path -LiteralPath $kp) {
            $k = Get-Item -LiteralPath $kp
            Write-Host ('  nssmParams[' + $s + ']:')
            foreach ($n in ($k.GetValueNames() | Sort-Object)) {
                $vn = if ([string]::IsNullOrEmpty($n)) { '(default)' } else { $n }
                $v = $k.GetValue($n)
                if ($v -is [byte[]]) { $vs = 'bytes[' + $v.Length + ']=' + (([BitConverter]::ToString($v)) -replace '-', '') }
                else { $vs = Esc (Cut ([string]$v) 300) }
                Write-Host ('    ' + $vn + ' = ' + $vs)
            }
        } else { Write-Host ('  nssmParams[' + $s + ']=ABSENT (not an nssm-wrapped service, or no Parameters key)') }
    } catch {
        Write-Host ('  UNKNOWN nssmParams ' + $s + ': ' + (Esc (Cut $_.Exception.Message 200)))
    }
}

# Child processes: nssm.exe is the service PID; the real backend is its child. The child's start
# time is the independent, event-log-free timestamp of the restart.
try {
    Write-Host 'relevantProcesses (python/nssm/uvicorn/nginx/redis):'
    $q = "Name like '%python%' or Name like '%nssm%' or Name like '%uvicorn%' or Name like '%nginx%' or Name like '%redis%'"
    $np = 0
    foreach ($pr in (Get-CimInstance Win32_Process -Filter $q -ErrorAction Stop | Sort-Object CreationDate)) {
        $np++
        if ($np -gt $CapTaskA) { Write-Host ('  CAP-HIT process list truncated at ' + $CapTaskA); break }
        Write-Host ('  pid=' + $pr.ProcessId + ' ppid=' + $pr.ParentProcessId + ' name=' + (Esc $pr.Name) + ' created=' + $(if ($pr.CreationDate) { Ts $pr.CreationDate } else { 'NULL' }))
        Write-Host ('    cmd=' + (Esc (Cut ([string]$pr.CommandLine) 300)))
    }
    Write-Host ('relevantProcessCount=' + $np)
} catch {
    Write-Host ('UNKNOWN process list: ' + (Esc (Cut $_.Exception.Message 200)))
}

Write-Host ''
Write-Host '=== [7/7] event timeline: System service events + TaskScheduler operational, 72h ==='
$since = (Get-Date).AddHours(-72)
Write-Host ('windowSince=' + (Ts $since))

function DumpEvents([string]$log, [int[]]$ids, [string]$label, [string]$matchText) {
    try {
        $flt = @{ LogName = $log; StartTime = $since }
        if ($ids -and $ids.Count -gt 0) { $flt['Id'] = $ids }
        $ev = @(Get-WinEvent -FilterHashtable $flt -ErrorAction Stop)
        if ($matchText) { $ev = @($ev | Where-Object { $_.Message -match $matchText }) }
        $ev = @($ev | Sort-Object TimeCreated)
        Write-Host ($label + ' count=' + $ev.Count)
        $i = 0
        foreach ($e in $ev) {
            $i++
            if ($i -gt $CapEv) { Write-Host ('  CAP-HIT ' + $label + ' printed ' + $CapEv + ' of ' + $ev.Count); break }
            $props = ''
            $pn = 0
            foreach ($pv in $e.Properties) {
                $pn++
                if ($pn -gt 4) { break }
                $props += ' p' + $pn + '=' + (Esc (Cut ([string]$pv.Value) 60))
            }
            Write-Host ('  ' + (Ts $e.TimeCreated) + ' id=' + $e.Id + ' lvl=' + $e.Level + ' src=' + (Esc $e.ProviderName) + $props)
        }
    } catch {
        # A missing/disabled log throws. Report UNKNOWN, never an empty count (fail-closed):
        # "no events" and "could not read the log" are different facts and must not look alike.
        Write-Host ($label + ' UNKNOWN: ' + (Esc (Cut $_.Exception.Message 200)))
    }
}

# 7036 = state change, 7034 = crashed, 7031 = unexpected termination + SCM recovery action,
# 7024 = terminated with an error, 7045 = a service was INSTALLED (i.e. someone re-wrapped it),
# 7040 = start type changed, 1074/6008 = shutdown / unexpected shutdown.
DumpEvents 'System' @(7036,7034,7031,7024,7045,7040,1074,6008) 'systemSvcEvents(all services)' ''
DumpEvents 'System' @(7036,7034,7031,7024) ('systemSvcEvents(' + $Svc + ')') 'backend8147'
DumpEvents 'Application' @(1000,1001,1002) 'applicationCrashEvents' ''

try {
    $tsLog = Get-WinEvent -ListLog 'Microsoft-Windows-TaskScheduler/Operational' -ErrorAction Stop
    Write-Host ('taskSchedulerLogEnabled=' + $tsLog.IsEnabled + ' recordCount=' + $tsLog.RecordCount)
} catch {
    Write-Host ('taskSchedulerLogEnabled=UNKNOWN: ' + (Esc (Cut $_.Exception.Message 160)))
}
# 100 started / 102 completed / 200 action started / 201 action completed (carries the result
# code) / 202 action failed / 140,141 updated. 201+202 are what prove what the .py actually did.
DumpEvents 'Microsoft-Windows-TaskScheduler/Operational' @(100,102,200,201,202,140,141) 'taskSchedulerEvents(all)' ''
DumpEvents 'Microsoft-Windows-TaskScheduler/Operational' @(100,102,200,201,202) 'taskSchedulerEvents(voice-health-agent)' 'voice-health-agent'

Write-Host ''
# Honest scope statement. The ONLY filesystem effect anywhere in this run is the wire wrapper
# materialising this script into $env:TEMP before executing it (gzip payload exceeds the 18432-byte
# raw cap, so it ships compressed -- same mechanism as Step B). Nothing under investigation is
# touched: no write to C:\backend, no registry write, no start/stop/kill, no task or service change.
Write-Host 'READ-ONLY-ASSERT: no write under investigation, no start/stop, no kill, no task/service/registry change'
Write-Host ('READ-ONLY-CAVEAT: wire wrapper wrote its own copy to ' + (Join-Path $env:TEMP 'trae_vhagent8147.ps1') + ' -- temp artifact only')
Write-Host 'VHAGENT8147-DONE'
