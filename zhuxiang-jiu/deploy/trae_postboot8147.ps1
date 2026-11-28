# READ-ONLY post-reboot verification probe POSTBOOT8147 for 8.147.66.237 (zyjiu.com).
#
# Trigger: the user reset the built-in Administrator password through the Aliyun console
# (ModifyInstanceAttribute under the hood) and then rebooted the instance from the console.
# The password itself never travelled through this channel and is never read or printed here.
#
# FOUR facts to establish, and nothing else:
#   1. did the rotation land?  pwdLastSet must no longer be 2026-09-23 19:07:50,
#      pwdExpires must be in the future, adsi PasswordExpired 1 -> 0, UserFlags 8389121 -> 513,
#      and Security must carry a 4724 (password reset) event.
#   2. did the workload come back?  nginx8147 / redis8147 / backend8147 Running (all three were
#      regStart=2 AUTO in BOOTCHK2) and https://zyjiu.com/login.html == 200 / 15810B /
#      sha16 E0A8F27F0B10284C.
#   3. did the brute force stop?  3389 was narrowed to 111.17.0.0/16 + 111.17.30.39/32 at ~09:0x
#      on 2026-11-11 and has never been re-checked since. Last known 4625 was 07:37:46 from
#      111.53.209.185 with substatus 0xC000006A (wrong password). Also: any SUCCESSFUL 4624
#      from outside would mean the attacker got in before the door was closed.
#   4. td12: does C:\backend\scripts\voice_health_agent.py exist, and does it touch a service?
#      The \voice-health-agent task runs every PT10M anchored at :x8:01 and backend8147 restarted
#      at 04:58:06 and 09:18:06 -- both exactly 5 s later. Task-level enumeration cannot see
#      inside a .py, so the file itself is the evidence. lastResult=2 is ambiguous: it is either
#      ERROR_FILE_NOT_FOUND (script absent, so it does nothing) or the script's own exit code.
#
# THIS SCRIPT WRITES NOTHING. No file, no registry value, no account change, no service state
# change, no firewall rule, no scheduled task. Every verb below is a query: Get-CimInstance,
# Get-WinEvent, Get-Service, Get-Process, Get-ScheduledTask, Test-Path, Get-Content, netstat,
# Invoke-WebRequest, [ADSI] property reads, `net accounts` (display-only).
# The only process-scoped mutation is SecurityProtocol |= Tls12, needed for the HTTPS check.
#
# Fail-closed discipline (security hard rules 2.3): a query that throws is reported as UNKNOWN,
# never as 0. Get-WinEvent throwing the localised "no events match the selection criteria" is
# the one exception -- that is a genuine zero -- and the zh-CN wording is rebuilt from code
# points so this file stays PURE ASCII (a literal CJK string in a file read by
# [IO.File]::ReadAllText loses its BOM and is decoded as GBK by PS 5.1, arriving as mojibake
# that silently stops matching = false negative with no error).
#
# Disclosure discipline: no secret value is read or printed. Anything credential-shaped in a
# file line degrades to len+sha16. SIDs, account names, IPs and timestamps are not secrets.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }

$Acct  = 'Administrator'
$Now   = Get-Date
$T1h   = $Now.AddHours(-1)
$T3h   = $Now.AddHours(-3)
$T24h  = $Now.AddDays(-1)
$Cut   = [datetime]'2026-11-11 09:00:00'   # SG convergence finished shortly after this
$OldPLS = '2026-09-23 19:07:50'            # BOOTCHK8147 measured pwdLastSet
$OldPEXP = '2026-11-04 19:07:50'           # BOOTCHK8147 measured pwdExpires
$Agent = 'C:\backend\scripts\voice_health_agent.py'

$CnNoMatch = [string]::Join('', [char[]]@(0x627E, 0x4E0D, 0x5230, 0x4EFB, 0x4F55, 0x4E0E, 0x6307, 0x5B9A, 0x7684, 0x9009, 0x62E9, 0x6761, 0x4EF6, 0x5339, 0x914D, 0x7684, 0x4E8B, 0x4EF6))
$NoMatchRe = '(?i)(No events were found that match the specified selection criteria|' + [regex]::Escape($CnNoMatch) + ')'
$Findings = New-Object System.Collections.ArrayList
$script:EvReal = $false
$script:PLS = $null
$script:PEXP = $null

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Note($m) { [void]$Findings.Add([string]$m); Write-Host ('    * ' + $m) }

function FmtDate($d) {
    if ($null -eq $d) { return '<null>' }
    try { return ([datetime]$d).ToString('yyyy-MM-dd HH:mm:ss') } catch { return '<unparseable>' }
}
function Sha16([string]$s) {
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes([string]$s))
    return (([BitConverter]::ToString($h)) -replace '-', '').Substring(0, 16)
}
function Mask([string]$s) {
    return [regex]::Replace([string]$s, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
}
function SafeStr([string]$s) {
    $t = Mask $s
    if ($t -match '(?i)(secret|password|passwd|token|api_key|apikey|access_key|authorization)') {
        return ('<REDACTED len=' + ([string]$s).Length + ' fp=' + (Sha16 $s) + '>')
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
function EvTry([hashtable]$filter, [string]$label) {
    $script:EvReal = $false
    try {
        $r = @(Get-WinEvent -FilterHashtable $filter -ErrorAction Stop | Where-Object { $_ })
        $script:EvReal = $true
        return $r
    } catch {
        $msg = Flat ([string]$_.Exception.Message) 160
        if ($msg -match $NoMatchRe) { $script:EvReal = $true; return @() }
        Info ('    QUERY-FAILED [' + $label + '] :: ' + $msg + '  => UNKNOWN, not 0')
        return @()
    }
}
function Cnt([int]$n, [string]$label) {
    if (-not $script:EvReal) { return ($label + '=UNKNOWN') }
    return ($label + '=' + $n)
}
# language-independent field access: Properties[i] survives a zh-CN build, message text does not
function P($ev, [int]$i) {
    try {
        $ps = $ev.Properties
        if ($null -eq $ps -or $i -ge @($ps).Count) { return '<none>' }
        $v = @($ps)[$i].Value
        if ($null -eq $v) { return '<null>' }
        return ([string]$v)
    } catch { return '<err>' }
}
function Hexs([string]$s) {
    try { return ('0x{0:X8}' -f [Convert]::ToInt64([string]$s)) } catch { return $s }
}

Write-Host ('probe=POSTBOOT8147 target=' + $Acct + ' mode=READ-ONLY-WRITES-NOTHING')
Write-Host ('now=' + (FmtDate $Now) + ' sgConvergenceCut=' + (FmtDate $Cut))

# ---------------------------------------------------------------- 1
Step '[1/4] did the console password reset actually land?'
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $boot = $os.LastBootUpTime
    Info ('LastBootUpTime=' + (FmtDate $boot) + ' uptimeMinutes=' + [math]::Round(($Now - [datetime]$boot).TotalMinutes, 1))
    if ([datetime]$boot -gt $Now.AddHours(-3)) {
        Note ('BOOT-CONFIRMED: LastBootUpTime is within the last 3h, so the console reboot really happened (BOOTCHK8147 saw 2026-09-23 19:07:44)')
    } else {
        Note ('BOOT-NOT-CONFIRMED: LastBootUpTime=' + (FmtDate $boot) + ' is older than 3h => the instance may NOT have restarted, which would also mean the new password is NOT in effect yet')
    }
} catch { Note ('Win32_OperatingSystem FAILED :: ' + (Flat ([string]$_.Exception.Message) 140)) }

try {
    $u = Get-LocalUser -Name $Acct -ErrorAction Stop
    $script:PLS = $u.PasswordLastSet
    $script:PEXP = $u.PasswordExpires
    Info ('Get-LocalUser: Enabled=' + $u.Enabled + ' SID=' + $u.Sid)
    Info ('PasswordLastSet=' + (FmtDate $u.PasswordLastSet) + '  PasswordExpires=' + (FmtDate $u.PasswordExpires) + '  LastLogon=' + (FmtDate $u.LastLogon))
    Info ('PasswordChangeableDate=' + (FmtDate $u.PasswordChangeableDate) + '  AccountExpires=' + (FmtDate $u.AccountExpires))
} catch { Note ('Get-LocalUser FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + ' => rotation state UNKNOWN') }

foreach ($pn in @('PasswordExpired', 'UserFlags', 'BadPasswordCount', 'AccountDisabled')) {
    try {
        $ad = [ADSI]("WinNT://./" + $Acct)
        $vv = $ad.Get($pn)
        Info ('adsi ' + $pn + '=' + $vv)
        if ($pn -eq 'PasswordExpired') { $script:PEXPIRED = $vv }
        if ($pn -eq 'UserFlags') { $script:UFLAGS = $vv }
        if ($pn -eq 'BadPasswordCount') { $script:BADPW = $vv }
    } catch { Info ('adsi ' + $pn + '=<unsupported: ' + (Flat ([string]$_.Exception.Message) 80) + '>') }
}

if ($null -ne $script:PLS) {
    $plsStr = FmtDate $script:PLS
    if ($plsStr -ceq $OldPLS) {
        Note ('VERDICT-1a FAIL: pwdLastSet is STILL ' + $plsStr + ' => the reset did not land')
    } else {
        Note ('VERDICT-1a PASS: pwdLastSet moved ' + $OldPLS + ' -> ' + $plsStr)
    }
} else { Note ('VERDICT-1a UNKNOWN: pwdLastSet could not be read') }

if ($null -ne $script:PEXP) {
    $pexpStr = FmtDate $script:PEXP
    if ([datetime]$script:PEXP -gt $Now) {
        Note ('VERDICT-1b PASS: pwdExpires=' + $pexpStr + ' is in the future (was ' + $OldPEXP + ')')
    } else {
        Note ('VERDICT-1b FAIL: pwdExpires=' + $pexpStr + ' is still in the past => NLA still cannot log on')
    }
} else { Note ('VERDICT-1b UNKNOWN: pwdExpires could not be read') }

if ($null -ne $script:PEXPIRED) {
    if ([string]$script:PEXPIRED -eq '0') { Note ('VERDICT-1c PASS: adsi PasswordExpired=0 (was 1)') }
    else { Note ('VERDICT-1c FAIL: adsi PasswordExpired=' + $script:PEXPIRED + ' (expected 0)') }
}
if ($null -ne $script:UFLAGS) {
    if ([string]$script:UFLAGS -eq '513') { Note ('VERDICT-1d PASS: UserFlags=513 = NORMAL_ACCOUNT only (was 8389121 = +PASSWORD_EXPIRED)') }
    else { Note ('VERDICT-1d INFO: UserFlags=' + $script:UFLAGS + ' (was 8389121; 513 was the expected value)') }
}

foreach ($eid in @(4724, 4723, 4738)) {
    $ev = EvTry @{ LogName = 'Security'; Id = $eid; StartTime = $T24h } ('Security ' + $eid + ' last24h')
    Write-Host ('    ' + (Cnt @($ev).Count ('Security ' + $eid + ' last24h')))
    $i = 0
    foreach ($e in $ev) {
        if ($i -ge 6) { Info ('    ... truncated'); break }
        Info ('      ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' id=' + $eid + ' subjectSid=' + (P $e 0) + ' subject=' + (P $e 1) + ' target=' + (P $e 5))
        $i++
    }
}
$ev4724 = EvTry @{ LogName = 'Security'; Id = 4724; StartTime = $T24h } 'Security 4724 recount'
if ($script:EvReal) {
    if (@($ev4724).Count -ge 1) { Note ('VERDICT-1e PASS: ' + @($ev4724).Count + 'x Security 4724 (password reset) in the last 24h') }
    else { Note ('VERDICT-1e WARN: zero 4724 in the last 24h. The console reset uses ModifyInstanceAttribute, which may not emit 4724 on every path -- judge 1a/1b/1c first. Also check log retention in [3/4] before trusting any zero.') }
} else { Note ('VERDICT-1e UNKNOWN: the 4724 query failed') }

Info 'net accounts raw (verbatim, for the Step B BEFORE re-confirm -- no CJK literal is matched here):'
try {
    foreach ($ln in @(net accounts 2>&1)) { Info ('  | ' + (Flat ([string]$ln) 120)) }
} catch { Info ('  | net accounts FAILED :: ' + (Flat ([string]$_.Exception.Message) 120)) }

# ---------------------------------------------------------------- 2
Step '[2/4] did the workload come back on its own? (BOOTCHK2 proved all three are AUTO)'
$known = @('nginx8147', 'redis8147', 'backend8147')
$runCount = 0
foreach ($sn in $known) {
    try {
        $sv = Get-CimInstance Win32_Service -Filter ("Name='" + $sn + "'") -ErrorAction Stop
        if ($null -eq $sv) { Info ($sn + ' NOT-REGISTERED-AS-SERVICE'); continue }
        $rk = Get-ItemProperty -Path ("HKLM:\SYSTEM\CurrentControlSet\Services\" + $sn) -Name Start -ErrorAction SilentlyContinue
        Info ($sn.PadRight(12) + ' state=' + $sv.State + ' startMode=' + $sv.StartMode + ' regStart=' + $(if ($null -ne $rk) { $rk.Start } else { '<na>' }) + ' pid=' + $sv.ProcessId + ' startName=' + $sv.StartName)
        if ($sv.State -eq 'Running') { $runCount++ }
    } catch { Info ($sn + ' QUERY-FAILED :: ' + (Flat ([string]$_.Exception.Message) 120)) }
}
if ($runCount -eq 3) { Note ('VERDICT-2a PASS: all three nssm services are Running after the reboot') }
else { Note ('VERDICT-2a FAIL: only ' + $runCount + '/3 nssm services are Running => the site is degraded') }

foreach ($pn in @('nginx', 'redis-server', 'python', 'nssm')) {
    $pr = @(Get-Process -Name $pn -ErrorAction SilentlyContinue)
    Info ($pn + '.exe count=' + $pr.Count)
    foreach ($p in $pr) {
        $cmd = ''
        try { $cmd = (Flat (SafeStr ([string](Get-CimInstance Win32_Process -Filter ("ProcessId=" + $p.Id)).CommandLine)) 150) } catch { }
        Info ('    pid=' + $p.Id + ' started=' + (FmtDate $p.StartTime) + ' cmd=' + $cmd)
    }
}

foreach ($url in @('https://zyjiu.com/login.html', 'https://zyjiu.com/')) {
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 25 -ErrorAction Stop
        $c = [string]$r.Content
        Info ($url + ' -> status=' + $r.StatusCode + ' rawLen=' + $r.RawContentLength + ' contentChars=' + $c.Length + ' sha16=' + (Sha16 $c))
        if ($url -like '*login.html') {
            if ([int]$r.StatusCode -eq 200 -and $c.Length -eq 15810 -and (Sha16 $c) -ceq 'E0A8F27F0B10284C') {
                Note ('VERDICT-2b PASS: login.html is byte-identical to the t18 baseline (200 / 15810B / E0A8F27F0B10284C)')
            } else {
                Note ('VERDICT-2b CHECK: login.html differs from the t18 baseline => status=' + $r.StatusCode + ' chars=' + $c.Length + ' sha16=' + (Sha16 $c) + ' (expected 200 / 15810 / E0A8F27F0B10284C). Not necessarily a fault: a byte-count vs char-count mismatch can explain it, so compare rawLen too.')
            }
        }
    } catch {
        Info ($url + ' -> FAILED :: ' + (Flat ([string]$_.Exception.Message) 130))
        if ($url -like '*login.html') { Note ('VERDICT-2b FAIL: the site is not answering from inside the box') }
    }
}
try {
    $ln = @(netstat -ano | Select-String ':3389\s')
    Info ('netstat 3389 lines=' + $ln.Count)
    foreach ($l in $ln) { Info ('    ' + (Flat ([string]$l) 110)) }
} catch { Info ('netstat FAILED :: ' + (Flat ([string]$_.Exception.Message) 110)) }

# ---------------------------------------------------------------- 3
Step '[3/4] did the brute force stop after the 3389 security group was narrowed?'
foreach ($lg in @('Security', 'System')) {
    try {
        $x = @(Get-WinEvent -ListLog $lg -ErrorAction Stop)[0]
        $first = $null
        try { $first = @(Get-WinEvent -FilterHashtable @{ LogName = $lg; StartTime = [datetime]'2000-01-01' } -MaxEvents 1 -ErrorAction Stop)[0] } catch { }
        Info ($lg.PadRight(9) + ' enabled=' + $x.IsEnabled + ' records=' + $x.RecordCount + ' sizeKB=' + [math]::Round($x.FileSize / 1KB) + '/' + [math]::Round($x.MaximumSizeInBytes / 1KB) + ' (' + [math]::Round(100 * $x.FileSize / $x.MaximumSizeInBytes) + '%) oldest=' + $(if ($first) { FmtDate $first.TimeCreated } else { '<unreadable>' }))
        if ($lg -eq 'Security') { $script:SecOldest = $(if ($first) { [datetime]$first.TimeCreated } else { $null }) }
    } catch { Info ($lg + ' UNAVAILABLE :: ' + (Flat ([string]$_.Exception.Message) 110)) }
}

$ev4625 = EvTry @{ LogName = 'Security'; Id = 4625; StartTime = $T24h } 'Security 4625 last24h'
$n24 = @($ev4625).Count
$afterCut = @($ev4625 | Where-Object { $_.TimeCreated -gt $Cut })
$last1h = @($ev4625 | Where-Object { $_.TimeCreated -gt $T1h })
Write-Host ('    ' + (Cnt $n24 '4625 last24h') + ' ; afterSgCut=' + $(if ($script:EvReal) { $afterCut.Count } else { 'UNKNOWN' }) + ' ; last1h=' + $(if ($script:EvReal) { $last1h.Count } else { 'UNKNOWN' }))
if ($n24 -gt 0) {
    $newest = $ev4625 | Sort-Object TimeCreated -Descending | Select-Object -First 1
    Info ('newest 4625 = ' + (FmtDate $newest.TimeCreated) + ' rec=' + $newest.RecordId + ' minutesAgo=' + [math]::Round(($Now - $newest.TimeCreated).TotalMinutes, 1) + ' user=' + (P $newest 5) + ' logonType=' + (P $newest 10) + ' status=' + (Hexs (P $newest 7)) + ' subStatus=' + (Hexs (P $newest 9)) + ' src=' + (P $newest 19))
}
$ips = @{}
foreach ($e in $ev4625) { $k = P $e 19; if ($k -and $k -ne '<none>') { $ips[$k] = 1 + $(if ($ips.ContainsKey($k)) { $ips[$k] } else { 0 }) } }
Info ('distinct 4625 source IPs last24h=' + $ips.Count)
$ips.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 8 | ForEach-Object { Info ('    ' + $_.Key + ' (' + $_.Value + ')') }
if ($script:EvReal) {
    if ($afterCut.Count -eq 0) {
        Note ('VERDICT-3a PASS: zero 4625 since the 3389 narrowing at ' + (FmtDate $Cut) + ' => the security group is holding and the brute force has stopped')
    } else {
        $an = $afterCut | Sort-Object TimeCreated -Descending | Select-Object -First 1
        Note ('VERDICT-3a FAIL: ' + $afterCut.Count + 'x 4625 AFTER the narrowing, newest ' + (FmtDate $an.TimeCreated) + ' from ' + (P $an 19) + ' => traffic is still reaching 3389')
    }
} else { Note ('VERDICT-3a UNKNOWN: the 4625 query failed') }
if ($script:SecOldest -and $script:SecOldest -gt $Cut) {
    Note ('VERDICT-3b CAVEAT: the Security log only reaches back to ' + (FmtDate $script:SecOldest) + ', which is AFTER the cut => every 4625 count above is truncated and cannot prove absence')
} else { Note ('VERDICT-3b OK: Security retention reaches back to ' + (FmtDate $script:SecOldest) + ', before the cut => the zero above is trustworthy') }

$ev4624 = EvTry @{ LogName = 'Security'; Id = 4624; StartTime = $T24h } 'Security 4624 last24h'
Write-Host ('    ' + (Cnt @($ev4624).Count '4624 last24h (all logon types)'))
$bad = @($ev4624 | Where-Object { (P $_ 8) -eq '3' -or (P $_ 8) -eq '10' })
Info ('4624 with LogonType 3 (network) or 10 (RemoteInteractive) last24h=' + $bad.Count)
$i = 0
foreach ($e in ($bad | Sort-Object TimeCreated -Descending)) {
    if ($i -ge 10) { Info ('    ... truncated'); break }
    Info ('    ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' logonType=' + (P $e 8) + ' user=' + (P $e 5) + ' authPkg=' + (P $e 10) + ' src=' + (P $e 18))
    $i++
}
$extBad = @($bad | Where-Object { $s = P $_ 18; $s -and $s -notmatch '^(127\.|172\.27\.|100\.100\.|::1|0\.0\.0\.0|-)$' })
if ($script:EvReal) {
    if ($extBad.Count -eq 0) { Note ('VERDICT-3c PASS: no successful network/interactive logon from an external address in 24h => nobody got in') }
    else {
        foreach ($e in ($extBad | Sort-Object TimeCreated -Descending | Select-Object -First 5)) {
            Note ('VERDICT-3c CRITICAL: SUCCESSFUL logon ' + (FmtDate $e.TimeCreated) + ' logonType=' + (P $e 8) + ' user=' + (P $e 5) + ' from ' + (P $e 18) + ' => treat as a possible breach')
        }
    }
} else { Note ('VERDICT-3c UNKNOWN: the 4624 query failed') }

$ev4740 = EvTry @{ LogName = 'Security'; Id = 4740; StartTime = $T24h } 'Security 4740 last24h'
Write-Host ('    ' + (Cnt @($ev4740).Count '4740 (lockout) last24h'))
foreach ($e in ($ev4740 | Sort-Object TimeCreated -Descending | Select-Object -First 4)) {
    Info ('    ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' lockedSid=' + (P $e 0) + ' lockedUser=' + (P $e 1))
}
$ev4767 = EvTry @{ LogName = 'Security'; Id = 4767; StartTime = $T24h } 'Security 4767 last24h'
Write-Host ('    ' + (Cnt @($ev4767).Count '4767 (manual unlock) last24h'))

# ---------------------------------------------------------------- 4
Step '[4/4] td12: is \voice-health-agent the thing that keeps restarting backend8147?'
try {
    $tk = @(Get-ScheduledTask -TaskName 'voice-health-agent' -ErrorAction Stop)
    foreach ($t in $tk) {
        $ti = Get-ScheduledTaskInfo -TaskName $t.TaskName -ErrorAction SilentlyContinue
        Info ('task=' + $t.TaskPath + $t.TaskName + ' state=' + $t.State + ' lastRun=' + $(if ($ti) { FmtDate $ti.LastRunTime } else { '<na>' }) + ' lastResult=' + $(if ($ti) { $ti.LastTaskResult } else { '<na>' }) + ' nextRun=' + $(if ($ti) { FmtDate $ti.NextRunTime } else { '<na>' }))
        foreach ($a in $t.Actions) { Info ('    action exec=' + $a.Execute + ' args=' + $a.Arguments + ' workdir=' + $a.WorkingDirectory) }
        if ($ti -and [string]$ti.LastTaskResult -eq '2') {
            Info '    lastResult=2 could be ERROR_FILE_NOT_FOUND or the script own exit code -- the existence check below decides which'
        }
    }
} catch { Info ('Get-ScheduledTask voice-health-agent FAILED :: ' + (Flat ([string]$_.Exception.Message) 130)) }

if (Test-Path -LiteralPath $Agent) {
    $bytes = [IO.File]::ReadAllBytes($Agent)
    $h = (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($bytes))) -replace '-', '')
    $lines = @(Get-Content -LiteralPath $Agent -ErrorAction SilentlyContinue)
    Info ('FOUND ' + $Agent + ' bytes=' + $bytes.Length + ' lines=' + $lines.Count + ' sha256=' + $h)
    Note ('VERDICT-4a: ' + $Agent + ' EXISTS (' + $bytes.Length + ' bytes) => lastResult=2 is the script own exit code, NOT ERROR_FILE_NOT_FOUND. The watchdog hypothesis is still alive and must be read out of the source below.')
    $re = '(?i)(sc\.exe|nssm|Start-Service|Stop-Service|Restart-Service|Set-Service|win32service|OpenSCManager|ControlService|StartService|ChangeServiceConfig|subprocess|os\.system|os\.popen|Popen|ctypes|pywin32|psutil|backend8147|uvicorn|schtasks)'
    $hits = @()
    $ln = 0
    foreach ($l in $lines) {
        $ln++
        if ([string]$l -match $re) { $hits += ('L' + $ln + ': ' + (Flat (SafeStr ([string]$l)) 200)) }
    }
    Info ('lines matching a service-control / process-spawn pattern=' + $hits.Count)
    $i = 0
    foreach ($hh in $hits) { if ($i -ge 25) { Info ('    ... truncated'); break }; Info ('    ' + $hh); $i++ }
    if ($hits.Count -eq 0) {
        Note ('VERDICT-4b: the script contains NO service-control or process-spawn construct => it cannot be restarting backend8147, and the watchdog hypothesis is finally dead')
    } else {
        Note ('VERDICT-4b CANDIDATE: ' + $hits.Count + ' matching line(s) above. Read them before concluding anything -- a match on the word "uvicorn" alone is not proof of a restart.')
    }
} else {
    Info ('NOT-FOUND ' + $Agent)
    Note ('VERDICT-4a: ' + $Agent + ' does NOT exist => lastResult=2 is ERROR_FILE_NOT_FOUND, the task body never runs, and it CANNOT be the watchdog. td12 closes with the task exonerated (but the 5-second alignment then needs another explanation).')
}

$ev7036 = EvTry @{ LogName = 'System'; Id = 7036; StartTime = $T3h } 'System 7036 last3h'
$b7036 = @($ev7036 | Where-Object { $_.Message -match 'backend8147' })
Write-Host ('    ' + (Cnt @($ev7036).Count 'System 7036 last3h') + ' ; of which backend8147=' + $b7036.Count)
$i = 0
foreach ($e in ($b7036 | Sort-Object TimeCreated)) {
    if ($i -ge 14) { Info ('    ... truncated'); break }
    Info ('    ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' msg=' + (Flat (SafeStr ([string]$e.Message)) 110))
    $i++
}
if ($script:EvReal) {
    if ($b7036.Count -le 1) { Note ('VERDICT-4c: only ' + $b7036.Count + ' backend8147 SCM transition(s) in the last 3h => no 10-minute restart loop since the reboot') }
    else { Note ('VERDICT-4c WARNING: ' + $b7036.Count + ' backend8147 SCM transitions in the last 3h => the periodic restart is STILL happening after the reboot, so whatever causes it survived the reboot') }
} else { Note ('VERDICT-4c UNKNOWN: the 7036 query failed') }

Write-Host ''
Write-Host '================= FINDINGS ================='
foreach ($f in $Findings) { Write-Host ('  * ' + $f) }
Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'POSTBOOT8147-DONE'
