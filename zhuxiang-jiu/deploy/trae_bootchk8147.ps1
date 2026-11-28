# READ-ONLY pre-reboot safety check BOOTCHK8147 for 8.147.66.237 (zyjiu.com).
#
# Why this probe exists: resetting the built-in Administrator password through the ECS
# control plane (ModifyInstanceAttribute -Password) is the only channel that does NOT leave
# the new secret sitting in cloud-assistant command history, but it only takes effect after
# an instance restart. Before recommending that restart we must prove the three things that
# actually serve the site come back by themselves. Prior evidence is not enough: we know
# backend8147 is AUTO_START (sc.exe qc, probe SCM8147) but nginx and redis-server were only
# ever observed as listening sockets, never as services, so their launcher is unknown.
#
# THIS SCRIPT WRITES NOTHING. No file, no registry value, no account change, no service state
# change, no scheduled task. Every command below is a query verb: Get-CimInstance /
# Get-ItemProperty / Test-Path / Get-LocalUser / Get-ScheduledTask. Nothing here can lock the
# operator out of the box and nothing here can stop a service.
#
# Fail-closed discipline (security hard rules 2.3): a query that throws is reported as
# QUERY-FAILED / UNKNOWN, never as an absent or zero result.
#
# PURE ASCII on purpose: Send reads this file with [IO.File]::ReadAllText, which drops a UTF-8
# BOM, so the box receives BOM-less UTF-8 that PS 5.1 decodes as ANSI/GBK. Any literal CJK
# string would arrive as mojibake and silently stop matching -- a false negative with no error.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Flat([string]$s, [int]$max) {
    $m = [string]$s
    $m = $m -replace "`r`n", ' | '
    $m = $m -replace "`n", ' | '
    $m = $m -replace "`r", ' | '
    $m = $m -replace '\s+', ' '
    if ($m.Length -gt $max) { $m = $m.Substring(0, $max) + '...' }
    return $m.Trim()
}

Write-Host ('probe=BOOTCHK8147 mode=READ-ONLY-WRITES-NOTHING')
Write-Host ('now=' + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))

# ---------------------------------------------------------------- 1
Step '[1/4] uptime and pending-reboot markers'
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $lb = $os.LastBootUpTime
    Info ('LastBootUpTime=' + ([datetime]$lb).ToString('yyyy-MM-dd HH:mm:ss') + ' uptimeHours=' + [math]::Round(((Get-Date) - [datetime]$lb).TotalHours, 2))
} catch { Info ('LastBootUpTime QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + '  => UNKNOWN') }

# A pending reboot means our restart would also flush whatever Windows was holding back.
foreach ($k in @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending',
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired',
        'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\PendingFileRenameOperations')) {
    try { Info ((Split-Path $k -Leaf) + ' present=' + (Test-Path -LiteralPath $k)) }
    catch { Info ((Split-Path $k -Leaf) + ' QUERY-FAILED => UNKNOWN') }
}

# ---------------------------------------------------------------- 2
Step '[2/4] do the site-serving components self-start? (StartMode is the whole question)'
foreach ($n in @('nginx', 'redis', 'backend8147', 'AliyunService', 'TermService', 'SessionEnv', 'UmRdpService', 'W3SVC', 'wuauserv')) {
    try {
        $s = @(Get-CimInstance Win32_Service -Filter ("Name='" + $n + "'") -ErrorAction Stop)
        if ($s.Count -lt 1) { Info ($n + ' NOT-REGISTERED-AS-SERVICE (so it must be launched some other way -- see [3/4])'); continue }
        foreach ($x in $s) {
            Info ($n + ' state=' + $x.State + ' startMode=' + $x.StartMode + ' startName=' + $x.StartName + ' path=' + (Flat ([string]$x.PathName) 130))
        }
    } catch { Info ($n + ' QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + '  => UNKNOWN') }
}

# ---------------------------------------------------------------- 3
Step '[3/4] if not a service, what launches it? (process tree + Run keys + scheduled tasks)'
foreach ($p in @('nginx', 'redis-server', 'python', 'nssm')) {
    try {
        $pr = @(Get-CimInstance Win32_Process -Filter ("Name='" + $p + ".exe'") -ErrorAction Stop)
        Info ($p + '.exe count=' + $pr.Count)
        foreach ($x in $pr) {
            $par = '<unknown>'
            try {
                $pp = @(Get-CimInstance Win32_Process -Filter ("ProcessId=" + [int]$x.ParentProcessId) -ErrorAction Stop)
                if ($pp.Count -gt 0) { $par = ($pp[0].Name + '(' + $pp[0].ProcessId + ')') } else { $par = ('pid' + $x.ParentProcessId + '-ALREADY-EXITED') }
            } catch { $par = ('pid' + $x.ParentProcessId + '-QUERY-FAILED') }
            Info ('    pid=' + $x.ProcessId + ' parent=' + $par + ' started=' + $(try { ([datetime]$x.CreationDate).ToString('yyyy-MM-dd HH:mm:ss') } catch { '<unknown>' }) + ' cmd=' + (Flat ([string]$x.CommandLine) 150))
        }
    } catch { Info ($p + ' QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + '  => UNKNOWN') }
}

foreach ($rk in @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run')) {
    try {
        if (-not (Test-Path -LiteralPath $rk)) { Info ($rk + ' MISSING'); continue }
        $pr = Get-ItemProperty -LiteralPath $rk -ErrorAction Stop
        $ent = @($pr.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' })
        Info ($rk + ' entries=' + $ent.Count)
        foreach ($e in $ent) { Info ('    ' + $e.Name + ' = ' + (Flat ([string]$e.Value) 130)) }
    } catch { Info ($rk + ' QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 110) + '  => UNKNOWN') }
}

try {
    $all = @(Get-ScheduledTask -ErrorAction Stop)
    $en = @($all | Where-Object { $_.State -ne 'Disabled' })
    Info ('scheduledTasks total=' + $all.Count + ' notDisabled=' + $en.Count)
    $hits = @($en | Where-Object {
            $t = $_
            @($t.Actions | Where-Object { ([string]$_.Execute + ' ' + [string]$_.Arguments) -match '(?i)nginx|redis|nssm|backend|uvicorn' })
        })
    Info ('notDisabled tasks referencing nginx/redis/nssm/backend/uvicorn=' + $hits.Count)
    foreach ($h in $hits) {
        Info ('    task=' + $h.TaskPath + $h.TaskName + ' state=' + $h.State)
        foreach ($a in @($h.Actions)) { Info ('        exec=' + (Flat ([string]$a.Execute) 100) + ' args=' + (Flat ([string]$a.Arguments) 100)) }
    }
} catch { Info ('Get-ScheduledTask QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + '  => UNKNOWN, do NOT conclude there are none') }

# ---------------------------------------------------------------- 4
Step '[4/4] disk headroom and the exact account we are about to touch'
try {
    foreach ($d in @(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' -ErrorAction Stop)) {
        Info ('drive=' + $d.DeviceID + ' freeGB=' + [math]::Round($d.FreeSpace / 1GB, 2) + ' sizeGB=' + [math]::Round($d.Size / 1GB, 2))
    }
} catch { Info ('LogicalDisk QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + '  => UNKNOWN') }

try {
    $u = Get-LocalUser -Name 'Administrator' -ErrorAction Stop
    Info ('Administrator enabled=' + $u.Enabled + ' pwdLastSet=' + $(try { ([datetime]$u.PasswordLastSet).ToString('yyyy-MM-dd HH:mm:ss') } catch { '<null>' }) + ' pwdExpires=' + $(try { ([datetime]$u.PasswordExpires).ToString('yyyy-MM-dd HH:mm:ss') } catch { '<null>' }) + ' sid=' + $u.SID.Value)
} catch { Info ('Get-LocalUser QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + '  => UNKNOWN') }

# The password policy we intend to tighten afterwards, captured as the BEFORE state so the
# change is auditable rather than asserted.
try {
    $na = (net accounts) 2>&1
    foreach ($ln in @($na)) { $t = Flat ([string]$ln) 120; if ($t) { Info ('net accounts | ' + $t) } }
} catch { Info ('net accounts QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + '  => UNKNOWN') }

Write-Host 'BOOTCHK8147-DONE'
