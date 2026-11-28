# READ-ONLY follow-up probe BOOTCHK2 for 8.147.66.237 (zyjiu.com).
#
# Why: BOOTCHK8147 (InvokeId t-wl072qtob5vc6ps, 2026-11-11 09:25:28) proved that nginx and
# redis-server are NOT launched by Run keys or by a scheduled task -- both are children of an
# nssm.exe whose own parent is services.exe(712), i.e. all three site components are
# nssm-wrapped Windows SERVICES:
#     nssm pid=4632 (started 2026-10-10 22:18:48) -> nginx.exe pid=6092 -> nginx.exe pid=1436
#     nssm pid=4304 (started 2026-10-11 09:43:56) -> redis-server.exe pid=3936
#     nssm pid=6800 (started 2026-11-11 09:18:06) -> python.exe pid=4596 (uvicorn :8000)
# BOOTCHK8147 only asked Win32_Service for the literal names 'nginx' and 'redis' and got
# NOT-REGISTERED, so the StartMode of the two wrappers is still unknown. backend8147 is known
# AUTO_START (sc.exe qc). If either wrapper is Manual, a reboot would NOT bring the site back
# and the ModifyInstanceAttribute password channel would be unusable. That is the only question
# this probe exists to answer. Win32_Service.ProcessId is matched against the three nssm pids
# above so the mapping is proven, not guessed.
#
# Secondary question: BOOTCHK8147 also surfaced a scheduled task \voice-health-agent running
# C:\backend\scripts\voice_health_agent.py. An earlier investigation (probe SCM8147) concluded
# "no scheduled task references nssm/backend8147" and therefore ruled out a task-based watchdog
# as the initiator of an unexplained backend restart at 04:58:06. That conclusion used a narrower
# match than 'backend' and is now suspect. python.exe pid=4596 started at 09:18:06, i.e. the
# backend restarted AGAIN between the 07:40:30 and 09:25:28 probes, so whatever does this is
# still doing it. This probe enumerates every enabled task whose action could start or restart a
# service, which is read-only and settles it.
#
# THIS SCRIPT WRITES NOTHING. Query verbs only: Get-CimInstance / Get-ItemProperty / Test-Path /
# Get-ScheduledTask / Get-ScheduledTaskInfo. No file, no registry value, no account change, no
# service state change, no task change. Nothing here can stop a service or lock anyone out.
#
# Fail-closed (security hard rules 2.3): a query that throws is reported as QUERY-FAILED /
# UNKNOWN, never as an absent or zero result.
#
# PURE ASCII on purpose: Send reads this file with [IO.File]::ReadAllText, which drops a UTF-8
# BOM, so the box receives BOM-less UTF-8 that PS 5.1 decodes as ANSI/GBK. Any literal CJK string
# would arrive as mojibake and silently stop matching -- a false negative with no error. Note the
# zh-CN 'net accounts' lines are read at RUNTIME from the box and pass through fine; only literals
# baked into this file would break.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

# The three nssm host pids observed by BOOTCHK8147, used to prove the name -> workload mapping.
$KnownNssm = @{ 4632 = 'nginx(pid6092->1436)'; 4304 = 'redis-server(pid3936)'; 6800 = 'uvicorn:8000(pid4596)' }

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Note($m) { Write-Host ('    * ' + $m) }
function Flat([string]$s, [int]$max) {
    $m = [string]$s
    $m = $m -replace "`r`n", ' | '
    $m = $m -replace "`n", ' | '
    $m = $m -replace "`r", ' | '
    $m = $m -replace '\s+', ' '
    if ($m.Length -gt $max) { $m = $m.Substring(0, $max) + '...' }
    return $m.Trim()
}

Write-Host 'probe=BOOTCHK2 mode=READ-ONLY-WRITES-NOTHING'
Write-Host ('now=' + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))

# ---------------------------------------------------------------- 1
Step '[1/3] every nssm-wrapped service -- registry Start value is the reboot answer'
try {
    $svcs = @(Get-CimInstance Win32_Service -ErrorAction Stop | Where-Object { ([string]$_.PathName) -match '(?i)nssm' })
    Info ('nssmWrappedServices=' + $svcs.Count)
    $manual = 0
    $unknown = 0
    foreach ($s in $svcs) {
        $start = 'UNKNOWN'
        $delayed = 'UNKNOWN'
        try {
            $sp = Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $s.Name) -ErrorAction Stop
            $start = [string]$sp.Start
            $delayed = [string]$sp.DelayedAutostart
        } catch { Info ('    ' + $s.Name + ' registry QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 110)) }
        $startTxt = switch ($start) { '2' { 'AUTO' } '3' { 'MANUAL-WILL-NOT-COME-BACK' } '4' { 'DISABLED-WILL-NOT-COME-BACK' } '0' { 'BOOT' } '1' { 'SYSTEM' } default { 'UNKNOWN' } }
        if ($startTxt -like '*WILL-NOT-COME-BACK*') { $manual++ }
        if ($start -eq 'UNKNOWN') { $unknown++ }
        Info ('svc name=' + $s.Name + ' pid=' + $s.ProcessId + ' state=' + $s.State + ' regStart=' + $start + ' (' + $startTxt + ')' + ' delayed=' + $delayed + ' cimStartMode=' + $s.StartMode + ' startName=' + $s.StartName)
        if ($KnownNssm.ContainsKey([int]$s.ProcessId)) { Note ('    MAPPED-TO-KNOWN-WORKLOAD: ' + $KnownNssm[[int]$s.ProcessId]) }
        try {
            $pk = 'HKLM:\SYSTEM\CurrentControlSet\Services\' + $s.Name + '\Parameters'
            if (Test-Path -LiteralPath $pk) {
                $pp = Get-ItemProperty -LiteralPath $pk -ErrorAction Stop
                Info ('     app=' + (Flat ([string]$pp.Application) 110) + ' dir=' + (Flat ([string]$pp.AppDirectory) 80))
                Info ('     args=' + (Flat ([string]$pp.AppParameters) 110))
            } else { Info '     Parameters key MISSING => UNKNOWN workload' }
        } catch { Info ('     Parameters QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 100)) }
    }
    if ($svcs.Count -lt 1) { Note 'no nssm service found at all => CONTRADICTS BOOTCHK8147 process tree, treat reboot as UNSAFE' }
    elseif ($manual -gt 0 -or $unknown -gt 0) { Note ('REBOOT-UNSAFE: ' + $manual + ' service(s) will not self-start and ' + $unknown + ' could not be determined => do NOT reboot until fixed') }
    else { Note ('REBOOT-SAFE-FOR-SERVICES: all ' + $svcs.Count + ' nssm services are AUTO => nginx, redis and backend8147 all come back by themselves after a restart') }
} catch {
    Info ('Win32_Service QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + '  => UNKNOWN, reboot must be treated as UNSAFE')
}

# ---------------------------------------------------------------- 2
Step '[2/3] voice-health-agent task definition (BOOTCHK8147 found it, SCM8147 missed it)'
try {
    $t = @(Get-ScheduledTask -TaskName 'voice-health-agent' -ErrorAction Stop)
    if ($t.Count -lt 1) { Info 'voice-health-agent NOT FOUND now => it may have been removed since 09:25:28' }
    foreach ($x in $t) {
        Info ('task=' + $x.TaskPath + $x.TaskName + ' state=' + $x.State)
        foreach ($a in @($x.Actions)) {
            Info ('  action exec=' + (Flat ([string]$a.Execute) 100) + ' args=' + (Flat ([string]$a.Arguments) 100) + ' workdir=' + (Flat ([string]$a.WorkingDirectory) 80))
        }
        foreach ($tr in @($x.Triggers)) {
            $rep = ''
            try { $rep = ('interval=' + [string]$tr.Repetition.Interval + ' duration=' + [string]$tr.Repetition.Duration) } catch { $rep = 'no-repetition' }
            Info ('  trigger type=' + $tr.CimClass.CimClassName + ' enabled=' + $tr.Enabled + ' ' + $rep)
        }
        try {
            $i = Get-ScheduledTaskInfo -InputObject $x -ErrorAction Stop
            Info ('  lastRun=' + (Flat ([string]$i.LastRunTime) 30) + ' lastResult=' + $i.LastTaskResult + ' nextRun=' + (Flat ([string]$i.NextRunTime) 30))
        } catch { Info ('  Get-ScheduledTaskInfo QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 110)) }
    }
} catch { Info ('Get-ScheduledTask(voice-health-agent) QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + '  => UNKNOWN, do NOT conclude it is absent') }

# ---------------------------------------------------------------- 3
Step '[3/3] any enabled task able to start/stop/restart a service? (the watchdog hunt)'
try {
    $all = @(Get-ScheduledTask -ErrorAction Stop)
    $en = @($all | Where-Object { $_.State -ne 'Disabled' })
    Info ('scheduledTasks total=' + $all.Count + ' notDisabled=' + $en.Count)
    $hits = @($en | Where-Object {
            $task = $_
            @($task.Actions | Where-Object {
                    (([string]$_.Execute) + ' ' + ([string]$_.Arguments)) -match '(?i)\bsc\.exe\b|\bnet\s+start\b|Restart-Service|Start-Service|Stop-Service|nssm\s+(start|restart|stop)|schtasks'
                }).Count -gt 0
        })
    Info ('notDisabled tasks able to change a service state=' + $hits.Count)
    foreach ($h in $hits) {
        Info ('    task=' + $h.TaskPath + $h.TaskName + ' state=' + $h.State)
        foreach ($a in @($h.Actions)) { Info ('        exec=' + (Flat ([string]$a.Execute) 90) + ' args=' + (Flat ([string]$a.Arguments) 110)) }
    }
    if ($hits.Count -eq 0) { Note 'no task-based service watchdog => the 04:58:06 and 09:18:06 backend restarts still have no named initiator' }
} catch { Info ('Get-ScheduledTask QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + '  => UNKNOWN, do NOT conclude there are none') }

Write-Host 'BOOTCHK2-DONE'
