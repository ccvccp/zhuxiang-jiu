# READ-ONLY security review probe SEC8147 for 8.147.66.237 (zyjiu.com).
#
# Authorised scope (user chose "read-only review"): establish four facts and nothing else.
#   1. is the built-in Administrator still LOCKED OUT right now?
#   2. is the network brute force STILL RUNNING in the last hour (4625 / 4740 counts, source IPs)?
#   3. what port is RDP ACTUALLY listening on (registry vs live socket)?
#   4. what does the host firewall allow on that port? (the security group itself is NOT
#      visible from inside the guest; it is queried separately through the Aliyun OpenAPI
#      DescribeSecurityGroupAttribute -- a different, equally read-only channel.)
#
# THIS SCRIPT WRITES NOTHING. No file, no registry value, no account change, no unlock, no
# firewall rule, no service state change, no scheduled task. Every command below is a query
# verb: Get-WinEvent / wevtutil / Get-ItemProperty / Get-NetFirewall* / Get-LocalUser /
# Get-LocalGroupMember / netstat -ano / [ADSI] property reads. `net user X` (no arguments
# after the name) is display-only. Nothing here can lock, unlock, rename or disconnect
# anything, and nothing here can lock the operator out of the box.
#
# Prior evidence this probe builds on (probe REBOOT8147 + SCM8147, 2026-11-11):
#   04:40:18 .. 05:08:21  nine Security 4625, LogonType 3 (network), SubjectSid S-1-0-0,
#                         TargetUserName Administrator / administrator, reason "unknown user name"
#   04:47:03              Security 4740, locked SID S-1-5-21-...-500 (the built-in Administrator)
#   04:58:06              SCM stop+start of backend8147 -- UNRELATED to the brute force: every
#                         attempt failed and the account was already locked 11 min earlier
#   05:05 .. 05:12        three 4624 with S-1-5-18 / LogonType 5 = this cloud-assistant agent
#   nginx access log      64.181.206.63 scanning many API paths, all 401
#   Security log was 17476/20480 KB (85%) full => retention is the first thing to re-check,
#   because a wrapped log would make any "0 in the last hour" meaningless.
#
# Fail-closed discipline (security hard rules 2.3): a query that throws is reported as
# UNKNOWN, never as 0. One exception is handled explicitly and is the reason this probe
# differs from SCM8147: Get-WinEvent throws "No events were found that match the specified
# selection criteria" (a zh-CN build throws the localised equivalent of that sentence, rebuilt
# below from code points) when a PERFECTLY VALID
# query simply matches nothing. That is a real zero, and treating it as UNKNOWN is what made
# SCM8147 unable to distinguish "7035 never happened" from "the query was broken". The regex
# below matches both languages; every other throw still yields UNKNOWN.
#
# Disclosure discipline: no secret value is ever read or printed. 4625/4624 message text is
# masked before it reaches the wire; anything still credential-shaped degrades to len+sha16.
# SID / account names / IPs are not secrets and ARE reported -- they are the whole point.
# All lists are capped because the cloud assistant truncates Output.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct      = 'Administrator'
$Back1h    = (Get-Date).AddHours(-1)
$Back24h   = (Get-Date).AddDays(-1)
$Back3d    = (Get-Date).AddDays(-3)
# The zh-CN wording of that throw, rebuilt from code points so this file stays PURE ASCII.
# Reason (learned the hard way): Send reads the script with [IO.File]::ReadAllText, which
# strips a UTF-8 BOM, so the box receives a BOM-less UTF-8 file that PS 5.1 decodes as
# ANSI/GBK -- any literal CJK string arrives as mojibake and silently stops matching
# (a false negative, with no error). A code-point-built string has no such problem.
$CnNoMatch = [string]::Join('', [char[]]@(0x627E, 0x4E0D, 0x5230, 0x4EFB, 0x4F55, 0x4E0E, 0x6307, 0x5B9A, 0x7684, 0x9009, 0x62E9, 0x6761, 0x4EF6, 0x5339, 0x914D, 0x7684, 0x4E8B, 0x4EF6))
$NoMatchRe = '(?i)(No events were found that match the specified selection criteria|' + [regex]::Escape($CnNoMatch) + ')'
$Findings  = New-Object System.Collections.ArrayList
$script:EvErr = ''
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
    $r = [string]$s
    $r = [regex]::Replace($r, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
    return $r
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

# fail-closed event query. $script:EvErr is '' on success. $script:EvReal is $true when the
# returned count is a genuine count (including a genuine zero) and $false when the query died
# for an unknown reason -- callers must print UNKNOWN in that case.
function EvTry([hashtable]$filter, [string]$label) {
    $script:EvErr = ''
    $script:EvReal = $false
    try {
        $r = @(Get-WinEvent -FilterHashtable $filter -ErrorAction Stop | Where-Object { $_ })
        $script:EvReal = $true
        return $r
    } catch {
        $msg = Flat ([string]$_.Exception.Message) 160
        if ($msg -match $NoMatchRe) {
            $script:EvErr = ''
            $script:EvReal = $true
            return @()
        }
        $script:EvErr = $msg
        Info ('    QUERY-FAILED [' + $label + '] :: ' + $msg + '  => UNKNOWN, not 0')
        return @()
    }
}

function Cnt([int]$n, [string]$label) {
    if (-not $script:EvReal) { return ($label + '=UNKNOWN') }
    return ($label + '=' + $n)
}

Write-Host ('probe=SEC8147 target=' + $Acct + ' mode=READ-ONLY-WRITES-NOTHING')
Write-Host ('now=' + (FmtDate (Get-Date)) + ' oneHourAgo=' + (FmtDate $Back1h) + ' oneDayAgo=' + (FmtDate $Back24h))

# ---------------------------------------------------------------- 1
Step '[1/7] log retention -- can Security still see the last hour at all?'
foreach ($lg in @('Security', 'System', 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational', 'Microsoft-Windows-TerminalServices-RemoteConnectionManager/Operational')) {
    try { $l = @(Get-WinEvent -ListLog $lg -ErrorAction Stop) }
    catch { Info ('  log=' + $lg + ' UNAVAILABLE :: ' + (Flat ([string]$_.Exception.Message) 110)); continue }
    if ($l.Count -lt 1) { Info ('  log=' + $lg + ' UNAVAILABLE (no rows)'); continue }
    $x = $l[0]
    # OldestRecord returns null on this box (PS 5.1), so derive the oldest surviving record by
    # asking the log itself for its first event instead of trusting that property.
    $first = $null
    try { $first = @(Get-WinEvent -LogName $lg -MaxEvents 1 -Oldest -ErrorAction Stop)[0] } catch { $first = $null }
    $pct = 0
    try { $pct = [math]::Round(($x.FileSize / [math]::Max(1, $x.MaximumSizeInBytes)) * 100, 0) } catch { $pct = 0 }
    Info ('  log=' + $lg + ' enabled=' + $x.IsEnabled + ' records=' + $x.RecordCount + ' oldest=' + (FmtDate $first.TimeCreated) + ' sizeKB=' + [math]::Round($x.FileSize / 1024, 0) + '/' + [math]::Round($x.MaximumSizeInBytes / 1024, 0) + ' (' + $pct + '%)')
    if ($null -ne $first) {
        if ($first.TimeCreated -gt $Back1h) {
            Note ('log ' + $lg + ' oldest surviving record is ' + (FmtDate $first.TimeCreated) + ' => it does NOT cover the full last hour; a 0 count below is NOT proof that nothing happened')
        } elseif ($first.TimeCreated -gt $Back24h) {
            Info ('    (covers the last hour, but NOT the full 24h)')
        }
    }
}

# ---------------------------------------------------------------- 2
Step '[2/7] is the built-in Administrator still locked out RIGHT NOW?'
$adsiOk = $false
try {
    $o = [ADSI]('WinNT://./' + $Acct + ',user')
    [void]$o.Get('Name')
    $adsiOk = $true
    foreach ($p in @('AccountDisabled', 'LockoutTime', 'BadPasswordAttempts', 'PasswordExpired', 'UserFlags')) {
        try { Info ('  adsi ' + $p + '=' + $o.Get($p)) } catch { Info ('  adsi ' + $p + '=<unsupported: ' + (Flat ([string]$_.Exception.Message) 60) + '>') }
    }
    try { Info ('  adsi LastLogin=' + (FmtDate $o.LastLogin)) } catch { Info '  adsi LastLogin=<n/a>' }
    try { Info ('  adsi PasswordLastChanged=' + (FmtDate $o.PasswordLastChanged)) } catch { Info '  adsi PasswordLastChanged=<n/a>' }
    try {
        $lt = [int64]$o.Get('LockoutTime')
        if ($lt -eq 0) {
            Note 'VERDICT-1a: LockoutTime=0 => Administrator is NOT locked out at this moment'
        } else {
            Note ('VERDICT-1b: LockoutTime=' + $lt + ' => ' + (FmtDate ([DateTime]::FromFileTime($lt))) + ' => the account IS STILL LOCKED OUT')
        }
    } catch { Note 'LockoutTime unreadable => lock state UNKNOWN from ADSI; the 4740 scan below is the fallback' }
} catch {
    Info ('  ADSI WinNT read failed :: ' + (Flat ([string]$_.Exception.Message) 140))
}
# second, independent path: the LocalAccounts module + `net user` (display-only)
try {
    $u = @(Get-LocalUser -Name $Acct -ErrorAction Stop)
    if ($u.Count -ge 1) {
        $z = $u[0]
        Info ('  Get-LocalUser: Enabled=' + $z.Enabled + ' SID=' + $z.SID + ' PasswordLastSet=' + (FmtDate $z.PasswordLastSet) + ' LastLogon=' + (FmtDate $z.LastLogon) + ' PasswordExpires=' + (FmtDate $z.PasswordExpires))
    }
} catch { Info ('  Get-LocalUser failed :: ' + (Flat ([string]$_.Exception.Message) 110)) }
$nu = $null
try { $nu = @(net user $Acct 2>&1) } catch { $nu = $null }
if ($null -ne $nu) {
    # zh-CN labels would have to be matched with CJK literals, which this pure-ASCII file
    # cannot carry. `net user X` output holds no secret (times, SID, group memberships,
    # logon hours), so print every non-blank line, capped, rather than filter on the label.
    # ADSI LockoutTime above remains the authoritative lock-state source.
    $nuN = 0
    foreach ($ln in $nu) {
        $s = [string]$ln
        if ($s.Trim().Length -lt 2) { continue }
        $nuN++
        if ($nuN -gt 28) { Info '  net user | ...capped at 28 lines'; break }
        Info ('  net user | ' + (SafeStr (Flat $s 120)))
    }
}
if (-not $adsiOk) { Note 'ADSI unavailable => could not read the authoritative lock state' }

# ---------------------------------------------------------------- 3
Step '[3/7] brute force STILL running? 4625 in the last hour and last 24h'
$ipRe = '\b(?:\d{1,3}\.){3}\d{1,3}\b'
foreach ($pair in @(@{ L = 'last1h'; T = $Back1h }, @{ L = 'last24h'; T = $Back24h }, @{ L = 'last3d'; T = $Back3d })) {
    $lbl = [string]$pair.L
    $ev = EvTry @{ LogName = 'Security'; Id = 4625; StartTime = $pair.T } ('4625 ' + $lbl)
    Info ('  ' + (Cnt $ev.Count ('4625 ' + $lbl)))
    if (-not $script:EvReal -or $ev.Count -eq 0) { continue }
    $byStatus = @{}
    $byTarget = @{}
    $byType = @{}
    $ips = @{}
    $newest = $null
    foreach ($e in $ev) {
        if ($null -eq $newest -or $e.TimeCreated -gt $newest) { $newest = $e.TimeCreated }
        $st = 'n/a'
        $tu = 'n/a'
        $lt = 'n/a'
        $ip = ''
        try {
            # documented 4625 property order; index 7 = Status, 5 = TargetUserName,
            # 10 = LogonType, 19 = IpAddress, 20 = IpPort. Fragile across builds, so the
            # message-text regex below is the cross-check and both are reported.
            $p = $e.Properties
            if ($p.Count -ge 8)  { $st = ('0x{0:X}' -f [uint32]$p[7].Value) }
            if ($p.Count -ge 6)  { $tu = [string]$p[5].Value }
            if ($p.Count -ge 11) { $lt = [string]$p[10].Value }
            if ($p.Count -ge 20) { $ip = [string]$p[19].Value }
        } catch { }
        if (-not $ip -or $ip -notmatch $ipRe) {
            $m = [regex]::Match([string]$e.Message, $ipRe)
            if ($m.Success) { $ip = $m.Value }
        }
        if ($byStatus.ContainsKey($st)) { $byStatus[$st]++ } else { $byStatus[$st] = 1 }
        if ($byTarget.ContainsKey($tu)) { $byTarget[$tu]++ } else { $byTarget[$tu] = 1 }
        if ($byType.ContainsKey($lt))   { $byType[$lt]++ }   else { $byType[$lt] = 1 }
        if ($ip) { if ($ips.ContainsKey($ip)) { $ips[$ip]++ } else { $ips[$ip] = 1 } }
    }
    Info ('    newest4625=' + (FmtDate $newest) + '  (minutes ago=' + [math]::Round(((Get-Date) - $newest).TotalMinutes, 1) + ')')
    Info ('    byStatus: ' + (($byStatus.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object { $_.Key + 'x' + $_.Value }) -join '  '))
    Info ('    byTargetUser: ' + (($byTarget.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 12 | ForEach-Object { $_.Key + 'x' + $_.Value }) -join '  '))
    Info ('    byLogonType: ' + (($byType.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object { 'type' + $_.Key + 'x' + $_.Value }) -join '  '))
    Info ('    distinctSourceIps=' + $ips.Count)
    foreach ($kv in ($ips.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 15)) {
        Info ('      src=' + $kv.Key + ' hits=' + $kv.Value)
    }
}
Info '  status key: 0xC0000064=unknown user name  0xC000006A=WRONG PASSWORD (username exists!)  0xC0000234=account locked  0xC000006D=generic  0xC0000193=account expired'
# 4740 = an account got locked out; 4767 = an account got UNLOCKED (would mean someone reset it)
foreach ($id in @(4740, 4767, 4724, 4722, 4726, 4738, 4720, 4728, 4732, 4756)) {
    $ev = EvTry @{ LogName = 'Security'; Id = $id; StartTime = $Back24h } ('id=' + $id)
    Info ('  ' + (Cnt $ev.Count ('id=' + $id + ' last24h')))
    foreach ($e in @($ev | Sort-Object TimeCreated -Descending | Select-Object -First 4)) {
        Info ('    ' + (FmtDate $e.TimeCreated) + ' | ' + (SafeStr (Flat ([string]$e.Message) 170)))
    }
}
Info '  id key: 4740=account locked out  4767=account UNLOCKED  4724/4724=an attempt was made to reset an account password  4722=account enabled  4726=account deleted  4738=account changed  4720=account created  4728/4732/4756=added to a security-local/admin group'
# was anyone SUCCESSFUL? 4624 by logon type, 4625 substatus aside, plus 4648 explicit-credential
foreach ($id in @(4624, 4648, 4778, 4779, 4768, 4769, 4776)) {
    $ev = EvTry @{ LogName = 'Security'; Id = $id; StartTime = $Back1h } ('id=' + $id)
    Info ('  ' + (Cnt $ev.Count ('id=' + $id + ' last1h')))
}
$ev4624 = EvTry @{ LogName = 'Security'; Id = 4624; StartTime = $Back1h } '4624 detail'
if ($script:EvReal -and $ev4624.Count -gt 0) {
    $byLt = @{}
    foreach ($e in $ev4624) {
        $t = 'n/a'
        try { $t = [string]$e.Properties[8].Value } catch { $t = 'n/a' }
        if ($byLt.ContainsKey($t)) { $byLt[$t]++ } else { $byLt[$t] = 1 }
    }
    Info ('    4624 byLogonType: ' + (($byLt.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object { 'type' + $_.Key + 'x' + $_.Value }) -join '  '))
    Info '    logon type key: 2=Interactive  3=Network  10=RemoteInteractive(RDP!)  5=Service  7=Unlock  9=NewCredentials'
    foreach ($e in @($ev4624 | Where-Object { ([string]$_.Properties[8].Value) -in @('2', '10', '7', '9') } | Sort-Object TimeCreated -Descending | Select-Object -First 6)) {
        Info ('    HUMAN-SHAPED ' + (FmtDate $e.TimeCreated) + ' | ' + (SafeStr (Flat ([string]$e.Message) 180)))
    }
}

# ---------------------------------------------------------------- 4
Step '[4/7] RDP: what port is ACTUALLY listening?'
$rdpPort = 0
$tsKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
$wsKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp'
try {
    $fd = Get-ItemProperty -LiteralPath $tsKey -ErrorAction Stop
    Info ('  fDenyTSConnections=' + $fd.fDenyTSConnections + '  (0=remote desktop ALLOWED, 1=denied)')
} catch { Info ('  ' + $tsKey + ' unreadable :: ' + (Flat ([string]$_.Exception.Message) 90)) }
try {
    $ws = Get-ItemProperty -LiteralPath $wsKey -ErrorAction Stop
    $rdpPort = [int]$ws.PortNumber
    Info ('  registry RDP-Tcp PortNumber=' + $rdpPort + '  UserAuthentication=' + $ws.UserAuthentication + '  SecurityLayer=' + $ws.SecurityLayer)
} catch { Info ('  RDP-Tcp key unreadable :: ' + (Flat ([string]$_.Exception.Message) 90)) }
$listen = @()
try {
    $ns = @(netstat -ano -p tcp 2>&1)
    foreach ($ln in $ns) {
        $s = [string]$ln
        if ($s -match '^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$') {
            $listen += [pscustomobject]@{ Port = [int]$Matches[1]; Pid = [int]$Matches[2] }
        }
    }
    Info ('  totalListeningTcpPorts=' + $listen.Count)
    Info ('  listeningPorts=' + ((($listen | Sort-Object Port | ForEach-Object { $_.Port }) -join ',')))
} catch { Info ('  netstat failed :: ' + (Flat ([string]$_.Exception.Message) 90)) }
if ($rdpPort -gt 0) {
    $hit = @($listen | Where-Object { $_.Port -eq $rdpPort })
    if ($hit.Count -ge 1) {
        $ownPid = $hit[0].Pid
        $pn = '<unknown>'
        try { $pn = (Get-Process -Id $ownPid -ErrorAction Stop).ProcessName } catch { $pn = '<gone>' }
        Note ('VERDICT-3: RDP port ' + $rdpPort + ' IS listening, owned by pid=' + $ownPid + ' name=' + $pn)
    } else {
        Note ('VERDICT-3b: registry says RDP port=' + $rdpPort + ' but NOTHING is listening on it => remote desktop is configured but not reachable right now')
    }
} else {
    Note 'RDP PortNumber unreadable => actual RDP port UNKNOWN'
}
$dflt = @($listen | Where-Object { $_.Port -eq 3389 })
Info ('  port3389Listening=' + ($dflt.Count -gt 0) + '  (a non-3389 RDP port only helps if 3389 is closed)')
foreach ($svcn in @('TermService', 'SessionEnv', 'UmRdpService', 'Winmgmt', 'AliyunService', 'aliyun-service')) {
    try {
        $s = @(Get-Service -Name $svcn -ErrorAction Stop)
        if ($s.Count -ge 1) { Info ('  svc ' + $svcn + ' status=' + $s[0].Status) }
    } catch { Info ('  svc ' + $svcn + ' <not installed>') }
}

# ---------------------------------------------------------------- 5
Step '[5/7] host firewall: what is allowed on the RDP port, and is the firewall even on?'
try {
    $prof = @(Get-NetFirewallProfile -ErrorAction Stop)
    foreach ($p in $prof) {
        Info ('  profile=' + $p.Name + ' enabled=' + $p.Enabled + ' defaultInbound=' + $p.DefaultInboundAction + ' defaultOutbound=' + $p.DefaultOutboundAction + ' logDropped=' + $p.LogBlocked)
    }
} catch { Info ('  Get-NetFirewallProfile failed :: ' + (Flat ([string]$_.Exception.Message) 100)) }
$portsToCheck = @()
if ($rdpPort -gt 0) { $portsToCheck += $rdpPort }
if ($portsToCheck -notcontains 3389) { $portsToCheck += 3389 }
foreach ($pt in $portsToCheck) {
    Info ('  --- inbound rules mentioning port ' + $pt + ' ---')
    $n = 0
    try {
        $pf = @(Get-NetFirewallPortFilter -ErrorAction Stop | Where-Object { $_.LocalPort -eq [string]$pt })
        foreach ($f in $pf) {
            $r = $null
            try { $r = $f | Get-NetFirewallRule -ErrorAction Stop } catch { $r = $null }
            if ($null -eq $r) { continue }
            $n++
            if ($n -gt 25) { Info '    ...capped at 25'; break }
            $addr = '<any>'
            try { $af = @($r | Get-NetFirewallAddressFilter -ErrorAction Stop); if ($af.Count -ge 1) { $addr = ($af[0].RemoteAddress -join ',') } } catch { }
            Info ('    rule="' + (Flat ([string]$r.DisplayName) 60) + '" enabled=' + $r.Enabled + ' action=' + $r.Action + ' dir=' + $r.Direction + ' profile=' + $r.Profile + ' remoteAddr=' + $addr)
        }
        if ($n -eq 0) { Info ('    (no enabled-or-disabled rule mentions port ' + $pt + '; default inbound policy decides)') }
    } catch { Info ('    port filter enumeration failed :: ' + (Flat ([string]$_.Exception.Message) 100)) }
}

# ---------------------------------------------------------------- 6
Step '[6/7] live TCP sessions to the RDP port right now (is the attacker connected?)'
try {
    $ns2 = @(netstat -ano -p tcp 2>&1)
    $rows = New-Object System.Collections.ArrayList
    foreach ($ln in $ns2) {
        $s = [string]$ln
        if ($s -match '^\s*TCP\s+(\S+):(\d+)\s+(\S+):(\d+)\s+(\S+)\s+(\d+)\s*$') {
            $rows += [pscustomobject]@{
                Local = $Matches[1] + ':' + $Matches[2]; Remote = $Matches[3] + ':' + $Matches[4]
                State = $Matches[5]; Pid = [int]$Matches[6]
            }
        }
    }
    Info ('  parsedTcpRows=' + $rows.Count)
    $r = @($rows | Where-Object { $_.State -eq 'ESTABLISHED' })
    Info ('  ESTABLISHED total=' + $r.Count)
    $grp = @{}
    foreach ($x in $r) {
        $rip = ($x.Remote -split ':')[0]
        if ($grp.ContainsKey($rip)) { $grp[$rip]++ } else { $grp[$rip] = 1 }
    }
    foreach ($kv in ($grp.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 15)) {
        Info ('    remote=' + $kv.Key + ' establishedConns=' + $kv.Value)
    }
    if ($rdpPort -gt 0) {
        $onRdp = @($rows | Where-Object { ($_.Local -split ':')[-1] -eq [string]$rdpPort -and $_.State -eq 'ESTABLISHED' })
        Info ('  ESTABLISHED on RDP port ' + $rdpPort + ' = ' + $onRdp.Count)
        foreach ($x in ($onRdp | Select-Object -First 8)) { Info ('    ' + $x.Local + ' <- ' + $x.Remote + ' pid=' + $x.Pid) }
        if ($onRdp.Count -eq 0) { Note ('VERDICT-2b: no live TCP session on RDP port ' + $rdpPort + ' at this instant') }
    }
} catch { Info ('  netstat -ano failed :: ' + (Flat ([string]$_.Exception.Message) 100)) }

# ---------------------------------------------------------------- 7
Step '[7/7] local principals (for the hardening decision later; READ-ONLY enumeration)'
try {
    $all = @(Get-LocalUser -ErrorAction Stop)
    Info ('  localUserCount=' + $all.Count)
    foreach ($z in ($all | Select-Object -First 20)) {
        Info ('    user=' + $z.Name + ' enabled=' + $z.Enabled + ' sid=' + $z.SID + ' pwdLastSet=' + (FmtDate $z.PasswordLastSet) + ' lastLogon=' + (FmtDate $z.LastLogon))
    }
} catch { Info ('  Get-LocalUser -All failed :: ' + (Flat ([string]$_.Exception.Message) 100)) }
foreach ($g in @('Administrators', 'Remote Desktop Users')) {
    try {
        $m = @(Get-LocalGroupMember -Group $g -ErrorAction Stop)
        Info ('  group "' + $g + '" members=' + $m.Count + ' -> ' + (($m | ForEach-Object { $_.Name }) -join ', '))
    } catch { Info ('  group "' + $g + '" read failed :: ' + (Flat ([string]$_.Exception.Message) 90)) }
}

Write-Host ''
Write-Host '======== SUMMARY ========'
foreach ($f in $Findings) { Write-Host ('  - ' + $f) }
Write-Host '  (facts 1-4: lock state = VERDICT-1 above; brute force still running = the last1h 4625 count'
Write-Host '   and newest4625 age above; RDP port = VERDICT-3 above; host firewall = section 5 above.'
Write-Host '   The SECURITY GROUP is not visible from inside the guest -- it is queried separately via'
Write-Host '   DescribeSecurityGroupAttribute, which is read-only too.)'
Write-Host 'SEC8147-DONE'
