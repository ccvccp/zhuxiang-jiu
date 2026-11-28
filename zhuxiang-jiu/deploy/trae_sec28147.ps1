# READ-ONLY follow-up probe SEC2-8147 for 8.147.66.237 (zyjiu.com).
#
# SEC8147 (InvokeId t-wl072qiit09quio, box time 2026-11-11 07:20:28) settled three of the
# four authorised facts and left four gaps. This probe closes them and nothing else.
#
#   GAP A  authoritative lock state. [ADSI]WinNT .Get('LockoutTime') threw "property not
#          found in the cache" on this build, so SEC8147 had to report UNKNOWN. Here:
#          System.DirectoryServices.AccountManagement UserPrincipal.IsLockedOut() -- a
#          different provider, and the one the OS itself uses -- plus `net accounts` to read
#          the lockout threshold / duration / observation window that govern the cycle.
#          SEC8147 saw 21x 4740 in 24 h spaced 20-35 min apart (05:19:44, 05:52:17,
#          06:11:26, 06:44:47) and 0x 4767. A PERMANENT lock cannot re-fire 4740: once
#          locked, further attempts return 0xC0000234 without a new 4740. So the cadence
#          itself implies lock -> auto-unlock on a finite duration -> re-lock. Confirm it.
#   GAP B  why the 4625 breakdown printed "n/a". SEC8147 read Properties[5]/[7]/[10] per
#          the documented 4625 layout; all three came back empty while Properties[19]
#          (IpAddress) worked and produced correct source IPs. The index map on build
#          10.0.26100 is therefore NOT the documented one. Rather than guess again, this
#          probe DUMPS index+value for every property of the newest 4625 so the real map is
#          read straight off the wire, and independently builds the status histogram by
#          regex-extracting the 0xC........ NTSTATUS code out of Message -- that hex code
#          is identical in zh-CN and en-US, so it is language-neutral and safe from a
#          pure-ASCII script. It matters a lot: 0xC0000064 = unknown user name (name
#          enumeration noise) but 0xC000006A = WRONG PASSWORD, which proves the username
#          exists and that real credentials are being guessed.
#   GAP C  what the unexplained foreign ESTABLISHED sessions are attached to. SEC8147
#          showed 57.155.141.116 holding 2 established connections but no local port.
#          RDP 3389 had 0 established, so it is not an attacker RDP session, but an
#          unidentified foreign endpoint on a production box deserves a port and an owner.
#   GAP D  bind address of the other listeners. SEC8147 listed 18 listening TCP ports
#          including 445 (SMB) and 6379 (Redis). The security group
#          (sg-0jl0vy0d9yxl6rcjhkbf, queried read-only via DescribeSecurityGroupAttribute)
#          allows only 8899/32-src, 443, 80, 3389, ICMP, 22 -- so neither 445 nor 6379 is
#          reachable from the internet today. But if either is bound to 0.0.0.0 instead of
#          127.0.0.1, one careless security-group edit turns it into an exposure.
#
# THIS SCRIPT WRITES NOTHING. Verbs used: `net accounts` (display-only, prints policy
# numbers and never a password), netstat -ano (display-only), Get-WinEvent, Get-NetFirewall
# Profile, Get-LocalUser, AccountManagement property reads. No unlock, no lockout-policy
# change, no firewall or security-group change, no account change, no service change, no
# registry write. Nothing here can lock the operator out of the box.
#
# Disclosure discipline: no secret value is read or printed. `net accounts` free text is
# masked; anything credential-shaped degrades to len+sha16. AccountManagement attributes
# are booleans, dates and a SID -- policy facts, never credentials -- and are printed as-is
# because masking them would destroy the answer this probe exists to give.
#
# Fail-closed (security hard rules 2.3): a query that throws is reported as UNKNOWN, never
# as 0. One exception, carried over from SEC8147 and the reason $NoMatchRe exists:
# Get-WinEvent throws "No events were found that match the specified selection criteria"
# (zh-CN builds throw the localised equivalent, rebuilt below from code points because the
# Send path strips a UTF-8 BOM and PS 5.1 then decodes this file as ANSI/GBK, which turns
# any literal CJK string into mojibake that silently stops matching) for a perfectly valid
# empty result. That is a real zero. Every other throw still yields UNKNOWN.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct    = 'Administrator'
$Back1h  = (Get-Date).AddHours(-1)
$Back24h = (Get-Date).AddDays(-1)
$CnNoMatch = [string]::Join('', [char[]]@(0x627E, 0x4E0D, 0x5230, 0x4EFB, 0x4F55, 0x4E0E, 0x6307, 0x5B9A, 0x7684, 0x9009, 0x62E9, 0x6761, 0x4EF6, 0x5339, 0x914D, 0x7684, 0x4E8B, 0x4EF6))
$NoMatchRe = '(?i)(No events were found that match the specified selection criteria|' + [regex]::Escape($CnNoMatch) + ')'
$Findings = New-Object System.Collections.ArrayList
$script:EvReal = $false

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
        $msg = Flat ([string]$_.Exception.Message) 150
        if ($msg -match $NoMatchRe) { $script:EvReal = $true; return @() }
        Info ('    QUERY-FAILED [' + $label + '] :: ' + $msg + '  => UNKNOWN, not 0')
        return @()
    }
}

function Cnt([int]$n, [string]$label) {
    if (-not $script:EvReal) { return ($label + '=UNKNOWN') }
    return ($label + '=' + $n)
}

# status histogram straight out of the Message text. The NTSTATUS code 0xC........ is the
# same string in every locale, so this works from a pure-ASCII script even though the
# surrounding labels are zh-CN. No Properties[] index is trusted here on purpose.
function Hist($arr, [string]$tag) {
    $h = @{}
    $adm = 0
    foreach ($x in $arr) {
        $m = [string]$x.Message
        $sc = 'no-status-code-in-message'
        $mm = [regex]::Match($m, '0xC[0-9A-Fa-f]{8}')
        if ($mm.Success) { $sc = $mm.Value.ToUpper() }
        if ($h.ContainsKey($sc)) { $h[$sc] = $h[$sc] + 1 } else { $h[$sc] = 1 }
        if ($m -match '(?i)administrator') { $adm++ }
    }
    $parts = @()
    foreach ($k in ($h.Keys | Sort-Object)) { $parts += ($k + 'x' + $h[$k]) }
    Info ('  ' + $tag + ' byStatus: ' + ($parts -join '  '))
    Info ('  ' + $tag + ' messages mentioning administrator: ' + $adm + ' / ' + @($arr).Count)
    return $h
}

Write-Host ('probe=SEC2-8147 target=' + $Acct + ' mode=READ-ONLY-WRITES-NOTHING')
Write-Host ('now=' + (FmtDate (Get-Date)) + ' oneHourAgo=' + (FmtDate $Back1h) + ' oneDayAgo=' + (FmtDate $Back24h))

# ---------------------------------------------------------------- 1
Step '[1/5] GAP A -- authoritative lock state, and the policy that governs the cycle'
$na = @(net accounts 2>&1)
$n = 0
foreach ($ln in $na) {
    $s = Flat ([string]$ln) 130
    if ($s.Length -lt 2) { continue }
    $n++
    if ($n -gt 22) { Info '  net accounts | ...capped at 22 lines'; break }
    Info ('  net accounts | ' + (SafeStr $s))
}

$locked = '<unknown>'
$ctx = $null
$up = $null
try {
    Add-Type -AssemblyName System.DirectoryServices.AccountManagement -ErrorAction Stop
    $ctx = New-Object System.DirectoryServices.AccountManagement.PrincipalContext([System.DirectoryServices.AccountManagement.ContextType]::Machine)
    $up = [System.DirectoryServices.AccountManagement.UserPrincipal]::FindByIdentity($ctx, $Acct)
    if ($null -eq $up) {
        $locked = '<principal-not-found>'
    } else {
        $io = $up.IsLockedOut()
        $locked = [string]$io
        Info ('  acctMgmt IsLockedOut=' + $io + ' Enabled=' + $up.Enabled + ' SID=' + $up.Sid)
        Info ('  acctMgmt PasswordNeverExpires=' + $up.PasswordNeverExpires + ' UserCannotChangePassword=' + $up.UserCannotChangePassword)
        Info ('  acctMgmt LastLogon=' + (FmtDate $up.LastLogon) + ' LastPasswordSet=' + (FmtDate $up.LastPasswordSet))
        Info ('  acctMgmt AccountExpirationDate=' + (FmtDate $up.AccountExpirationDate))
    }
} catch {
    $locked = '<query-failed: ' + (Flat ([string]$_.Exception.Message) 110) + '>'
    Info ('  acctMgmt unavailable :: ' + $locked)
}
try { if ($null -ne $up) { $up.Dispose() } } catch { }
try { if ($null -ne $ctx) { $ctx.Dispose() } } catch { }

if ($locked -eq 'True') {
    Note ('VERDICT-A1: IsLockedOut=True => ' + $Acct + ' IS STILL LOCKED OUT at ' + (FmtDate (Get-Date)))
} elseif ($locked -eq 'False') {
    Note ('VERDICT-A2: IsLockedOut=False => ' + $Acct + ' is NOT locked out at this instant. Combined with 21x 4740 in 24 h at a 20-35 min cadence and 0x 4767, the account is cycling lock -> auto-unlock on a finite lockout duration -> re-lock, i.e. the policy slows the brute force but never stops it')
} else {
    Note ('VERDICT-A3: lock state STILL unresolved (' + $locked + ') => reported as UNKNOWN, fail-closed; the 4740/4767 cadence is the only available signal')
}

$pe = $null
try { $pe = @(Get-LocalUser -Name $Acct -ErrorAction Stop)[0].PasswordExpires } catch { $pe = $null }
if ($null -ne $pe) {
    try {
        if ([datetime]$pe -lt (Get-Date)) {
            Note ('VERDICT-A4: the ' + $Acct + ' password EXPIRED on ' + (FmtDate $pe) + '. RDP-Tcp has UserAuthentication=1 (NLA on), and NLA cannot complete a logon with an expired password -- so right now the expiry is the ONLY thing between the brute force and a shell. It also means the operator cannot RDP in with that password either, and any hardening plan must include resetting it')
        } else {
            Info ('  password expires ' + (FmtDate $pe) + ' (still valid)')
        }
    } catch { Info '  PasswordExpires unparseable' }
}

# ---------------------------------------------------------------- 2
Step '[2/5] GAP B -- real 4625 property map on build 10.0.26100 + status histogram'
$e1 = EvTry @{ LogName = 'Security'; Id = 4625; StartTime = $Back1h } ('4625 last1h')
if (-not $script:EvReal) {
    Note 'the 4625 last1h query itself FAILED => whether the brute force is still running is UNKNOWN'
} else {
    Info (Cnt $e1.Count '4625 last1h')
    if (@($e1).Count -ge 1) {
        $one = @($e1)[0]
        Info ('  newest 4625 = ' + (FmtDate $one.TimeCreated) + ' recordId=' + $one.RecordId + ' provider=' + $one.ProviderName)
        $pc = -1
        try { $pc = $one.Properties.Count } catch { $pc = -1 }
        Info ('  Properties.Count=' + $pc + '  (the documented 4625 map claims 21: [5]=TargetUserName [7]=Status [10]=LogonType [19]=IpAddress)')
        $i = 0
        foreach ($pr in $one.Properties) {
            if ($i -gt 30) { Info '    ...capped at 31 properties'; break }
            $v = ''
            try { $v = [string]$pr.Value } catch { $v = '<unreadable>' }
            Info ('    [' + $i + '] ' + (SafeStr (Flat $v 70)))
            $i++
        }
        Info '  --- full Message of that same event, so the index map above can be labelled ---'
        $mi = 0
        foreach ($mLine in ([string]$one.Message -split "`r?`n")) {
            $t = Flat $mLine 110
            if ($t.Length -lt 1) { continue }
            $mi++
            if ($mi -gt 34) { Info '    ...capped'; break }
            Info ('    msg| ' + (SafeStr $t))
        }
    }
    $h1 = Hist $e1 'last1h'
    if ($h1.ContainsKey('0XC000006A')) {
        Note 'VERDICT-B1: status 0xC000006A (WRONG PASSWORD) is present => the attacker has a VALID username and is guessing its password. This is materially worse than name enumeration. Severity: HIGH'
    } elseif ($h1.ContainsKey('0XC0000064')) {
        Note 'VERDICT-B2: only 0xC0000064 (unknown user name) in the last hour => no credential has been verified yet, this is name-enumeration noise against a port that should never have been public. Severity: MEDIUM'
    } elseif ($h1.ContainsKey('0XC0000234')) {
        Note 'VERDICT-B3: only 0xC0000234 (account locked) in the last hour => the lockout policy is currently absorbing the attack'
    }
}

$e24 = EvTry @{ LogName = 'Security'; Id = 4625; StartTime = $Back24h } ('4625 last24h')
if ($script:EvReal) {
    Info (Cnt $e24.Count '4625 last24h')
    $h24 = Hist $e24 'last24h'
    if ($h24.ContainsKey('0XC000006A')) {
        Note ('VERDICT-B4: 0xC000006A (WRONG PASSWORD) occurred ' + $h24['0XC000006A'] + 'x in 24 h => a real username is being password-guessed, not just enumerated')
    }
    foreach ($k in @('0XC0000064', '0XC0000234', '0XC000006D', '0XC0000193')) {
        if ($h24.ContainsKey($k)) { Info ('  24h status ' + $k + ' x' + $h24[$k]) }
    }
}
Info '  status key: 0xC0000064=unknown user name  0xC000006A=WRONG PASSWORD (username exists!)  0xC0000234=account locked  0xC000006D=generic  0xC0000193=account expired  0xC0000072=account disabled'

# ---------------------------------------------------------------- 3
Step '[3/5] GAP C/D -- live sockets: what is bound where, and who is connected'
$ns = @(netstat -ano 2>&1)
$est = New-Object System.Collections.ArrayList
$lis = New-Object System.Collections.ArrayList
foreach ($ln in $ns) {
    $s = [string]$ln
    if ($s -notmatch '^\s*TCP\s+(\S+)\s+(\S+)\s+(\S+)\s+(\d+)\s*$') { continue }
    $row = [pscustomobject]@{ Local = $Matches[1]; Remote = $Matches[2]; State = $Matches[3]; Pid = [int]$Matches[4] }
    if ($row.State -eq 'ESTABLISHED') { [void]$est.Add($row) }
    elseif ($row.State -eq 'LISTENING') { [void]$lis.Add($row) }
}
Info ('parsedTcpRows: established=' + $est.Count + ' listening=' + $lis.Count + ' (from ' + $ns.Count + ' netstat lines)')

$rdpEst = @($est | Where-Object { $_.Local -match ':3389$' })
if ($rdpEst.Count -eq 0) {
    Note 'VERDICT-C1: zero ESTABLISHED sessions on local port 3389 => nobody is holding an RDP session on this box right now'
} else {
    Note ('VERDICT-C2: ' + $rdpEst.Count + ' ESTABLISHED session(s) ON RDP 3389 from ' + (($rdpEst | ForEach-Object { $_.Remote }) -join ', ') + ' => TREAT AS A POSSIBLE ACTIVE INTRUSION')
}

$foreign = @($est | Where-Object { $_.Remote -notmatch '^(127\.|\[?::1\]?)' })
Info ('non-loopback ESTABLISHED=' + $foreign.Count)
$fi = 0
foreach ($r in ($foreign | Sort-Object Remote)) {
    $fi++
    if ($fi -gt 25) { Info '  ...capped at 25 rows'; break }
    $pn = '<exited>'
    try { $pn = (Get-Process -Id $r.Pid -ErrorAction Stop).ProcessName } catch { }
    Info ('  local=' + $r.Local + ' <- remote=' + $r.Remote + ' pid=' + $r.Pid + ' name=' + $pn)
}

Info '  --- bind address of the ports worth caring about ---'
foreach ($p in @(3389, 445, 139, 135, 6379, 8000, 8899, 80, 443, 5985, 5986, 47001)) {
    $rows = @($lis | Where-Object { $_.Local -match (':' + [string]$p + '$') })
    if ($rows.Count -eq 0) { Info ('  port ' + $p + ' NOT listening'); continue }
    foreach ($r in $rows) {
        $pn = '<exited>'
        try { $pn = (Get-Process -Id $r.Pid -ErrorAction Stop).ProcessName } catch { }
        $bind = 'specific-ip'
        if ($r.Local -match '^(0\.0\.0\.0|\[::\]|\[::0\])') { $bind = 'ALL-INTERFACES' }
        elseif ($r.Local -match '^(127\.|\[?::1\]?)') { $bind = 'loopback-only' }
        Info ('  port ' + $p + ' local=' + $r.Local + ' bind=' + $bind + ' pid=' + $r.Pid + ' name=' + $pn)
    }
}
$allIf = @($lis | Where-Object { $_.Local -match '^(0\.0\.0\.0|\[::\]|\[::0\])' } | ForEach-Object { ($_.Local -replace '^.*:', '') } | Sort-Object { [int]$_ } -Unique)
Info ('  ports bound to ALL interfaces: ' + ($allIf -join ','))
$danger = @($allIf | Where-Object { @('135', '139', '445', '6379', '3389', '5985', '5986', '47001') -contains $_ })
if ($danger.Count -ge 1) {
    Note ('VERDICT-D2: these sensitive ports are bound to ALL interfaces: ' + ($danger -join ',') + '. The security group is the only thing keeping them off the internet, and it already allows 3389 from 0.0.0.0/0 -- so any of the others would be exposed by a single security-group edit')
}

# ---------------------------------------------------------------- 4
Step '[4/5] is the host firewall doing anything at all?'
$onCount = 0
$pf = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue)
foreach ($p in $pf) {
    $en = [string]$p.Enabled
    if ($en -eq 'True') { $onCount++ }
    Info ('  profile=' + $p.Name + ' enabled=' + $en + ' defaultInbound=' + $p.DefaultInboundAction + ' defaultOutbound=' + $p.DefaultOutboundAction)
}
if (@($pf).Count -ge 1 -and $onCount -eq 0) {
    Note 'VERDICT-D1: EVERY Windows firewall profile is DISABLED => inbound firewall rules are moot (including the enabled "Open RDP Port 3389" rule SEC8147 found) and the Aliyun security group is the ONLY network-layer control standing on this box'
} elseif ($onCount -ge 1) {
    Info ('  ' + $onCount + ' profile(s) enabled => inbound rules do apply')
} else {
    Note 'Get-NetFirewallProfile returned nothing => firewall state UNKNOWN, fail-closed'
}

# ---------------------------------------------------------------- 5
Step '[5/5] re-confirm the brute force is live at this exact second'
$eNow = EvTry @{ LogName = 'Security'; Id = 4625; StartTime = (Get-Date).AddMinutes(-10) } ('4625 last10m')
if ($script:EvReal) {
    Info (Cnt $eNow.Count '4625 last10m')
    if (@($eNow).Count -ge 1) {
        $nw = @($eNow)[0]
        $age = [math]::Round(((Get-Date) - $nw.TimeCreated).TotalMinutes, 1)
        Info ('  newest4625=' + (FmtDate $nw.TimeCreated) + ' minutesAgo=' + $age)
        if ($age -lt 10) { Note ('VERDICT-E1: a failed logon landed ' + $age + ' min ago => THE BRUTE FORCE IS STILL RUNNING RIGHT NOW, not a historical event') }
        foreach ($r in (@($eNow) | Select-Object -First 8)) {
            $ip = ''
            $mm = [regex]::Match([string]$r.Message, '\b(\d{1,3}\.){3}\d{1,3}\b')
            if ($mm.Success) { $ip = $mm.Value }
            Info ('    ' + (FmtDate $r.TimeCreated) + ' ip=' + $ip + ' rec=' + $r.RecordId)
        }
    } else {
        Note 'VERDICT-E2: zero 4625 in the last 10 minutes => the brute force has paused or stopped as of this probe'
    }
} else {
    Note 'the last-10-minutes 4625 query FAILED => current brute-force activity is UNKNOWN'
}

$e740 = EvTry @{ LogName = 'Security'; Id = 4740; StartTime = $Back24h } ('4740 last24h')
if ($script:EvReal) {
    Info (Cnt $e740.Count '4740 last24h')
    foreach ($r in (@($e740) | Select-Object -First 6)) { Info ('    lockout at ' + (FmtDate $r.TimeCreated) + ' rec=' + $r.RecordId) }
}
$e767 = EvTry @{ LogName = 'Security'; Id = 4767; StartTime = $Back24h } ('4767 last24h')
if ($script:EvReal) {
    Info (Cnt $e767.Count '4767 last24h  (4767 = account UNLOCKED)')
    if (@($e767).Count -eq 0 -and @($e740).Count -gt 1) {
        Note ('VERDICT-A5: ' + @($e740).Count + 'x 4740 but 0x 4767 in 24 h. Repeated 4740 without any explicit unlock event means the account is being released by lockout-DURATION expiry (which does not emit 4767), not by an administrator -- consistent with VERDICT-A2')
    }
}

Write-Host ''
Write-Host '======== SUMMARY ========'
foreach ($f in $Findings) { Write-Host ('  - ' + $f) }
if (@($Findings).Count -eq 0) { Write-Host '  (no notes produced -- read the sections above)' }
Write-Host 'SEC2-8147-DONE'
