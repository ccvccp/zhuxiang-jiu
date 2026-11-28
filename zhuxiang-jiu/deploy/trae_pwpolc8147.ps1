# Step B, third attempt: tighten the local password policy on 8.147.66.237 (zyjiu.com).
# Sentinel: PWPOLC8147-DONE
#
# WHY A THIRD SCRIPT. CORECHK8147 (InvokeId t-wl072syfxxkn7y8) settled both open questions
# that made attempts 1 and 2 fail, so this run is no longer guessing:
#
#   * The box is Windows Server 2025 Datacenter SERVER CORE. explorer.exe and mmc.exe are
#     ABSENT, so secpol.msc and gpedit.msc cannot be hosted even though both .msc files are
#     present on disk. A desktop session does not exist to log into. The GUI route I proposed
#     earlier was simply wrong for this machine; command line is the only way in.
#   * secedit /configure lied. Its own independent AFTER snapshot (a second secedit /export
#     run after the apply) showed all nine keys byte-identical to BEFORE -- that is the
#     authoritative evidence the write landed nowhere. Corroborating: Security 4739 (domain
#     policy changed) count is zero across the 22:18 run. Nothing reverted a write either:
#     Registry.pol does not exist under Machine or User, gpresult reports zero applied GPOs
#     and "local group policy ... filtered out: empty" on a WORKGROUP box. AliYunDun/Aegis is
#     running, but a revert by it would have produced a 4739 first. Verdict: secedit dropped
#     the entire [SystemAccess] section at validation time and still printed "task completed
#     successfully" 63/63. Do not retry that INF.
#   * net accounts failed ATOMICALLY. /maxpwage:0 is outside the documented range (1-999 or
#     UNLIMITED), and one bad parameter rejected the whole command line, so /minpwlen:14 and
#     /uniquepw:5 never got a turn. The 3952 text naming /MINPWLEN was net.exe filling an
#     option name into a generic message -- it pointed at the wrong knob.
#
# MECHANISM, CHOSEN BY THE USER: the ADSI WinNT domain object, ONE KNOB AT A TIME, with an
# independent secedit read-back after each. The reason is error quality. A DirectoryEntry
# write throws a real HRESULT plus a description, and a Win32-facility HRESULT can be fed to
# `net helpmsg` for human text. That is strictly better than net.exe's generic 3952 and than
# secedit claiming success while writing nothing. Each knob is applied on a FRESH ADSI object
# so the property cache holds exactly one dirty value and SetInfo cannot smuggle a second
# change along with it.
#
# WHAT IS AUTHORIZED (user, verbatim): "min length 0->14, enable history" plus the explicit
# choice "change to never expire". Three knobs and nothing else:
#   MinimumPasswordLength   0 -> 14
#   PasswordHistorySize     0 -> 5
#   MaximumPasswordAge     42 -> never
# MinimumPasswordAge is NOT authorized to change. SAM commonly refuses a non-zero password
# history while the minimum password age is 0, and the user was asked directly and chose
# "stop and ask me, do not add it yourself". So if knob K2 is rejected, this script STOPS,
# prints the exact HRESULT and the net helpmsg text, changes nothing further, and leaves the
# decision to the user. It must never write /minpwage on its own initiative.
#
# DELIBERATELY UNTOUCHED, asserted in [4/5]: LockoutBadCount / LockoutDuration /
# ResetLockoutCount stay literally 10/10/10, MinimumPasswordAge stays 0,
# ForceLogoffWhenHourExpire stays 0, ClearTextPassword stays 0. No account is created,
# renamed, enabled, disabled, unlocked or re-passworded. No service, scheduled task,
# firewall rule, GPO, Registry.pol or file outside $env:TEMP is created or modified. The
# Administrator password value is never read, printed or transmitted by this script.
#
# WHY THIS CANNOT LOCK ANYONE OUT: password policy is never validated against existing
# passwords. The 24-character password set at 21:08:48 stays valid; the new minimum binds
# only the NEXT change. The single genuine hazard is K3 -- if the WinNT provider encodes
# MaxPasswordAge in seconds rather than days, writing -1 could be misread and expire the
# account. Three guards: K3 runs LAST, every knob re-reads Get-LocalUser.PasswordExpires plus
# the authoritative adsi PasswordExpired bit, and K3 auto-rolls back to its own measured
# BEFORE value the instant the secedit read-back is anything other than -1 or the account
# shows as expiring.
#
# Fail-closed (security hard rules 2.3): a knob whose SetInfo throws, whose property name is
# absent, or whose independent read-back cannot be produced is reported UNKNOWN, never PASS.
# Temp files: secedit snapshots under $env:TEMP holding policy integers only, all deleted in
# the same run. No secrets anywhere in this file or in its output.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct = 'Administrator'
$Now = Get-Date
$StepA_PLS = '2026-11-11 21:08:48'   # measured by Step A; MUST still read this after the write
$Keys = @('MinimumPasswordLength', 'PasswordHistorySize', 'MaximumPasswordAge', 'MinimumPasswordAge',
    'LockoutBadCount', 'LockoutDuration', 'ResetLockoutCount', 'ForceLogoffWhenHourExpire',
    'ClearTextPassword')
$MustNotMove = @{
    'MinimumPasswordAge'         = '0'
    'LockoutBadCount'            = '10'
    'LockoutDuration'            = '10'
    'ResetLockoutCount'          = '10'
    'ForceLogoffWhenHourExpire'  = '0'
    'ClearTextPassword'          = '0'
}
$Findings = New-Object System.Collections.ArrayList

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }
function Note($m) { [void]$Findings.Add([string]$m); Write-Host ('    * ' + $m) }
function FmtDate($d) {
    if ($null -eq $d) { return '<null>' }
    try { return ([datetime]$d).ToString('yyyy-MM-dd HH:mm:ss') } catch { return '<unparseable>' }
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
function Get-Sha16([string]$s) {
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes([string]$s))
    return (([BitConverter]::ToString($h)) -replace '-', '').Substring(0, 16)
}
# Mask before anything reaches stdout. Policy integers are not secrets, but exception text can
# carry a connection string or a path fragment, so every foreign string goes through this.
function Mask([string]$s) {
    return [regex]::Replace([string]$s, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
}
function SafeStr([string]$s) {
    $t = Mask $s
    if ($t -match '(?i)(secret|passwd|token|api_key|apikey|access_key|authorization)') {
        return ('<REDACTED len=' + ([string]$s).Length + ' fp=' + (Get-Sha16 $s) + '>')
    }
    return $t
}
# secedit exports are UTF-16LE. Sniff the BOM, never assume an encoding.
function Read-TextAuto([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return @() }
    try { $b = [IO.File]::ReadAllBytes($path) } catch { return @() }
    if ($b.Length -eq 0) { return @() }
    $txt = ''
    if ($b.Length -ge 2 -and $b[0] -eq 0xFF -and $b[1] -eq 0xFE) {
        $txt = [Text.Encoding]::Unicode.GetString($b, 2, $b.Length - 2)
    } elseif ($b.Length -ge 3 -and $b[0] -eq 0xEF -and $b[1] -eq 0xBB -and $b[2] -eq 0xBF) {
        $txt = [Text.Encoding]::UTF8.GetString($b, 3, $b.Length - 3)
    } else {
        $txt = [Text.Encoding]::Default.GetString($b)
    }
    return @(($txt -split "`r?`n") | ForEach-Object { [string]$_ })
}
# Walk the whole inner-exception chain for a code. The WinNT provider wraps the useful HRESULT
# two levels down, and reporting only the outer message is how attempt 1 lost its diagnosis.
function HrOf($ex) {
    $e = $ex
    $best = ''
    while ($null -ne $e) {
        try {
            if ($e -is [Runtime.InteropServices.COMException]) {
                $ec = $e.ErrorCode
                if ($ec) { $best = ('0x{0:X8}' -f ([int64]$ec -band 0xFFFFFFFF)) }
            }
        } catch { }
        if ($best -eq '') {
            try {
                $h = $e.HResult
                if ($h) { $best = ('0x{0:X8}' -f ([int64]$h -band 0xFFFFFFFF)) }
            } catch { }
        }
        try { $e = $e.InnerException } catch { $e = $null }
    }
    if ($best -eq '') { return '<none>' }
    return $best
}
function MsgOf($ex) {
    $e = $ex
    $parts = @()
    while ($null -ne $e) {
        try { $parts += ([string]$e.Message) } catch { }
        try { $e = $e.InnerException } catch { $e = $null }
    }
    return (SafeStr (Flat ([string]::Join(' << ', $parts)) 320))
}
# A Win32-facility HRESULT (0x8007xxxx) decodes to a real sentence via net helpmsg.
function Win32Text([string]$hex) {
    if ([string]$hex -notmatch '^0x8007([0-9A-Fa-f]{4})$') { return '' }
    $code = 0
    try { $code = [Convert]::ToInt32($Matches[1], 16) } catch { return '' }
    if ($code -le 0) { return '' }
    $ls = @(net helpmsg $code 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    $t = SafeStr (Flat ([string]::Join(' ', $ls)) 200)
    if ($t -eq '') { return '' }
    return ('net helpmsg ' + $code + ' => ' + $t)
}

$stamp = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$Tmp = @()
function New-SnapPath([string]$tag) {
    $p = Join-Path ([string]$env:TEMP) ('pwpol3-' + $tag + '-' + $stamp + '.inf')
    $script:Tmp += $p
    return $p
}

Write-Host ('probe=PWPOLC8147 step=B-attempt3 mode=WRITES-PASSWORD-POLICY-ONLY target=' + $Acct)
Write-Host ('now=' + (FmtDate $Now) + ' host=' + $env:COMPUTERNAME)
Write-Host ('mechanism=ADSI WinNT domain object, one knob per fresh binding, independent secedit read-back each time')
Write-Host ('intendedChange=MinimumPasswordLength 0->14, PasswordHistorySize 0->5, MaximumPasswordAge 42d->never')
Write-Host ('failPolicy=stop on first rejected knob, never auto-add MinimumPasswordAge, never retry a failed knob')

# ------------------------------------------------------------------ policy snapshot
function Get-PolSnap([string]$tag, [string]$outPath) {
    $snap = @{ ok = $false; keys = @{}; n = 0 }
    if (Test-Path -LiteralPath $outPath) { try { Remove-Item -LiteralPath $outPath -Force } catch { } }
    $out = & secedit.exe /export /cfg $outPath /areas SECURITYPOLICY 2>&1
    if (-not (Test-Path -LiteralPath $outPath)) {
        Info ('    secedit /export [' + $tag + '] produced no file :: ' + (SafeStr (Flat ([string]($out -join ' ')) 160)))
        Info ('    => policy assertions for ' + $tag + ' are UNKNOWN, never PASS (fail-closed)')
        return $snap
    }
    foreach ($line in @(Read-TextAuto $outPath)) {
        $mm = [regex]::Match([string]$line, '^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$')
        if ($mm.Success) { $snap.keys[$mm.Groups[1].Value] = $mm.Groups[2].Value }
    }
    $snap.n = $snap.keys.Count
    Info ('    secedit snapshot [' + $tag + '] parsedKeys=' + $snap.n + ' tmp=' + $outPath)
    if ($snap.n -eq 0) { return $snap }   # fail-closed: an unparseable export proves nothing
    $snap.ok = $true
    return $snap
}
function Show-Snap([string]$tag, $snap) {
    if (-not $snap.ok) { Info ('      ' + $tag + '.* = <UNAVAILABLE>'); return }
    foreach ($k in $Keys) {
        $v = '<absent>'
        if ($snap.keys.Contains($k)) { $v = [string]$snap.keys[$k] }
        Info ('      ' + $tag + '.' + $k + ' = ' + $v)
    }
}
function KeyVal($snap, [string]$k) {
    if ($null -ne $snap -and $snap.ok -and $snap.keys.Contains($k)) { return [string]$snap.keys[$k] }
    return '<absent>'
}
# Printed verbatim with an index. NO CJK literal matching anywhere in this script: a Chinese
# string baked into a file PS 5.1 decodes as GBK arrives as mojibake and then silently stops
# matching -- a false negative with no error. Humans read the labels.
function Show-NetAccounts([string]$tag) {
    $ls = @(net accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ('    ' + $tag + ' net accounts lines=' + $ls.Count)
    for ($i = 0; $i -lt $ls.Count; $i++) { Info ('      ' + $tag + '[' + $i + '] ' + (SafeStr $ls[$i].Trim())) }
    return $ls
}
function Get-AcctState([string]$tag) {
    $st = @{ enabled = '<unreadable>'; pls = '<unreadable>'; pexp = '<unreadable>'; pexpired = '<unreadable>'; ok = $false }
    try {
        $u = Get-LocalUser -Name $Acct -ErrorAction Stop
        $st.enabled = [string]$u.Enabled
        $st.pls = FmtDate $u.PasswordLastSet
        $st.pexp = FmtDate $u.PasswordExpires
        $st.rawPexp = $u.PasswordExpires
    } catch { Info ('    Get-LocalUser [' + $tag + '] FAILED :: ' + (SafeStr (Flat ([string]$_.Exception.Message) 140))) }
    try {
        $ad = [ADSI]('WinNT://./' + $Acct)
        $st.pexpired = [string]$ad.Get('PasswordExpired')
        $st.ok = $true
    } catch { Info ('    adsi PasswordExpired [' + $tag + '] FAILED :: ' + (SafeStr (Flat ([string]$_.Exception.Message) 100))) }
    Info ('    ' + $tag + ' ' + $Acct + ': Enabled=' + $st.enabled + ' PasswordLastSet=' + $st.pls + ' PasswordExpires=' + $st.pexp + ' adsiPasswordExpired=' + $st.pexpired)
    return $st
}
# True when the account looks usable. Unknown reads are treated as NOT safe (fail-closed).
function Acct-Broken($st) {
    if (-not $st.ok) { return $true }
    if ([string]$st.enabled -ne 'True') { return $true }
    if ([string]$st.pexpired -ne '0') { return $true }
    try { if ($null -ne $st.rawPexp -and [datetime]$st.rawPexp -lt (Get-Date)) { return $true } } catch { }
    return $false
}

# ------------------------------------------------------------------ ADSI domain object
function New-Dom { return ([ADSI]('WinNT://' + $env:COMPUTERNAME)) }
function Dom-Names($dom) {
    try { return @($dom.Properties.PropertyNames | ForEach-Object { [string]$_ }) } catch { return @() }
}

# ------------------------------------------------------------------ 1 BEFORE
Step '[1/5] BEFORE: live policy, account state, and the ADSI domain object as it really is'
$snapBefore = Get-PolSnap 'before' (New-SnapPath 'before')
Show-Snap 'BEFORE' $snapBefore
[void](Show-NetAccounts 'BEFORE')
$stBefore = Get-AcctState 'BEFORE'

$adsiBefore = @{}
$adsiBound = $false
try {
    $d = New-Dom
    $adsiBound = $true
    # Enumerating Properties only shows what is ALREADY IN THE ADSI PROPERTY CACHE, and the
    # WinNT provider fills that cache at bind time with nothing but the seven intrinsic
    # IADsComputer attributes. Password-policy properties are dynamic: they enter the cache
    # only after GetInfo() or an explicit per-property Get(). Reading an empty enumeration as
    # "the provider does not support these" is a FALSE NEGATIVE, and that false negative is
    # exactly what killed attempt 3 (InvokeId t-wl072t0byoyoikg): propertyCount=7, all three
    # knobs judged UNKNOWN, ZERO Put() calls executed, machine untouched. Put() never needed
    # a primed cache in the first place -- it only marks a value dirty until SetInfo().
    # GetInfo() below is diagnostic and is allowed to fail; the authoritative per-knob
    # support test in [2/5] is an explicit Get(), not this enumeration.
    try {
        $d.psbase.GetInfo()
        Info ('    GetInfo() returned; property cache refreshed')
    } catch {
        Info ('    GetInfo() threw :: hr=' + (HrOf $_.Exception) + ' ' + (Flat ([string]$_.Exception.Message) 100))
        Info ('    => not fatal. GetInfo is diagnostic here; the per-knob Get() in [2/5] is the real support test')
    }
    $names = Dom-Names $d
    Info ('    ADSI WinNT://' + $env:COMPUTERNAME + ' schemaClass=' + $d.SchemaClassName + ' propertyCount=' + $names.Count)
    foreach ($n in ($names | Sort-Object)) {
        $v = '<unreadable>'
        try { $v = [string]$d.Properties[$n].Value } catch { $v = ('<err ' + (Flat ([string]$_.Exception.Message) 40) + '>') }
        # Property names and integers are not secrets, but the provider can hand back an owner
        # SID or an unexpected string, so everything still goes through SafeStr.
        Info ('      adsi.' + $n + ' = ' + (SafeStr $v))
        $adsiBefore[$n] = $v
    }
    if ($names.Count -eq 0) {
        Info ('    enumeration is still empty after GetInfo(). Deliberately NOT treated as "unsupported": an empty cache proves nothing about Get/Put, so [2/5] tests each property explicitly.')
    }
} catch { Note ('ADSI-BEFORE-FAILED: ' + (SafeStr (Flat ([string]$_.Exception.Message) 200)) + ' => cannot even bind WinNT://' + $env:COMPUTERNAME + ', aborting before any write') }

if (-not $snapBefore.ok) {
    Note ('ABORT: no BEFORE snapshot. Writing without a baseline would leave no way to roll back or to prove a no-op, so nothing is written.')
} elseif (-not $adsiBound) {
    Note ('ABORT: could not bind the ADSI domain object at all, so the write path chosen by the user is unavailable on this box. Nothing is written.')
} else {
    # ------------------------------------------------------------------ 2 knob plan
    Step '[2/5] Knob plan (sequential, stop on first rejection, K3 last because it is the only one that can expire an account)'
    $Knobs = @(
        @{ id = 'K1'; adsi = 'MinPasswordLength'; pol = 'MinimumPasswordLength'; want = '14'; label = 'minimum password length 0 -> 14' },
        @{ id = 'K2'; adsi = 'PasswordHistoryLength'; pol = 'PasswordHistorySize'; want = '5'; label = 'password history 0 -> 5' },
        @{ id = 'K3'; adsi = 'MaxPasswordAge'; pol = 'MaximumPasswordAge'; want = '-1'; label = 'maximum password age 42d -> never' }
    )
    foreach ($k in $Knobs) {
        # The support test is an explicit Get() on a FRESH binding, never the property cache.
        # Get() asks the provider for that one property, which is the only thing that can tell
        # "not cached" apart from "not supported" -- cache enumeration cannot make that call.
        # Get() also yields the rollback value in the SAME UNIT the provider will be written
        # back in, which matters for K3: WinNT MaxPasswordAge may count seconds while secedit
        # MaximumPasswordAge counts days, so restoring secedit's 42 through ADSI could mean a
        # 42-SECOND maximum age and expire the Administrator password instantly. Reading the
        # rollback value from the writing provider makes a unit mismatch structurally
        # impossible. secedit stays the success judge and nothing else.
        $have = '<unread>'
        $k.present = $false
        try {
            $dg = New-Dom
            $have = [string]$dg.Get($k.adsi)
            $iv = 0
            $k.present = [bool][int]::TryParse($have, [ref]$iv)
            if (-not $k.present) { Info ('      ' + $k.id + ' Get(' + $k.adsi + ') returned a non-integer (' + (SafeStr $have) + ') => no safe rollback value computable, so this knob will be reported UNKNOWN and not attempted') }
        } catch {
            $hrg = HrOf $_.Exception
            Info ('      ' + $k.id + ' explicit Get(' + $k.adsi + ') THREW :: hr=' + $hrg + ' ' + (MsgOf $_.Exception))
            $w32g = Win32Text $hrg
            if ($w32g -ne '') { Info ('        ' + $w32g) }
            Info ('      => this is a REAL provider verdict, not a cache artifact: the property is genuinely unavailable on this box')
        }
        $k.rollback = $have
        $seceB = KeyVal $snapBefore $k.pol
        Info ('    ' + $k.id + ' adsi.' + $k.adsi + ' -> secedit ' + $k.pol + ' | target=' + $k.want + ' | adsiGet=' + (SafeStr $have) + ' | seceditBefore=' + $seceB + ' | rollbackValue=' + (SafeStr $have) + ' | present=' + $k.present + ' | ' + $k.label)
        if ($k.present -and [string]$k.id -eq 'K3') {
            $a0 = 0
            $s0 = 0
            [void][int]::TryParse($have, [ref]$a0)
            [void][int]::TryParse($seceB, [ref]$s0)
            if ($s0 -gt 0 -and $a0 -eq ($s0 * 86400)) { Info ('      => UNIT RESOLVED: adsi ' + $a0 + ' == secedit ' + $s0 + 'd * 86400, so the WinNT provider counts SECONDS. Target -1 means "never" in either unit and rollback ' + $a0 + ' is already correctly scaled.') }
            elseif ($a0 -eq $s0) { Info ('      => UNIT RESOLVED: adsi and secedit agree at ' + $a0 + ', so the WinNT provider counts DAYS. Rollback ' + $a0 + ' is already correctly scaled.') }
            else { Info ('      => UNIT UNRESOLVED: adsi=' + $a0 + ' vs secedit=' + $s0 + '. Rollback still uses the adsi value ' + $a0 + ' because it was read from the same provider that will be written back, so NO unit conversion is ever performed.') }
        }
    }

    # ------------------------------------------------------------------ 3 apply
    Step '[3/5] APPLY one knob at a time on a fresh ADSI binding, independent secedit read-back after each'
    $applied = 0
    $stopped = $null
    foreach ($k in $Knobs) {
        $id = [string]$k.id
        Write-Host ''
        Info ('---- ' + $id + ': ' + $k.label)
        if (-not $k.present) {
            Note ($id + '-UNKNOWN: an explicit Get(' + $k.adsi + ') on WinNT://' + $env:COMPUTERNAME + ' did not yield a usable integer, so there is no safe rollback value and nothing was written for this knob. This is a provider verdict from Get(), not a property-cache artifact. Fail-closed: UNKNOWN, not PASS.')
            $stopped = $id
            break
        }
        $target = 0
        [void][int]::TryParse($k.want, [ref]$target)

        $writeErr = $null
        try {
            $d = New-Dom                       # fresh binding => exactly one dirty property
            $d.Put($k.adsi, $target)
            $d.SetInfo()
            Info ('      SetInfo(' + $k.adsi + '=' + $k.want + ') returned without throwing')
        } catch {
            $writeErr = $_.Exception
            $hr = HrOf $writeErr
            Info ('      SetInfo THREW: hr=' + $hr + ' :: ' + (MsgOf $writeErr))
            $w32 = Win32Text $hr
            if ($w32 -ne '') { Info ('      ' + $w32) }
        }

        # Independent read-back. Never trust the write call's own success signal: that is
        # precisely the error secedit made at 22:18, and the whole point of attempt 3.
        $snap = Get-PolSnap ($id.ToLower() + '-after') (New-SnapPath ($id.ToLower() + '-after'))
        $got = KeyVal $snap $k.pol
        Info ('      read-back secedit ' + $k.pol + ' = ' + $got + ' (target ' + $k.want + ')')
        $st = Get-AcctState ($id + '-after')

        if ($null -ne $writeErr) {
            $hr = HrOf $writeErr
            $w32 = Win32Text $hr
            Note ($id + '-REJECTED: SetInfo threw hr=' + $hr + ' :: ' + (MsgOf $writeErr) + $(if ($w32 -ne '') { ' | ' + $w32 } else { '' }) + ' | read-back ' + $k.pol + '=' + $got + ' (unchanged expected). Stopping here, no retry, no fallback value, and no unauthorised companion knob.')
            if ($id -eq 'K2') {
                Note ('K2-NEEDS-DECISION: this is the case the user was warned about. SAM commonly refuses a non-zero password history while MinimumPasswordAge is 0. Per the user instruction "stop and ask, do not add it yourself", MinimumPasswordAge was NOT touched and the script stops. Decision needed: authorize MinimumPasswordAge 0 -> 1, or drop the history requirement.')
            }
            $stopped = $id
            break
        }

        if (-not $snap.ok) {
            Note ($id + '-UNKNOWN: the write did not throw but no independent read-back could be produced, so the outcome is unverifiable. Fail-closed: UNKNOWN, not PASS. Leaving the value as written and stopping rather than compounding an unverified change.')
            $stopped = $id
            break
        }

        if ($got -ne $k.want) {
            # This is the secedit failure mode reproduced under a provider that cannot lie.
            Note ($id + '-NOOP: SetInfo returned success but ' + $k.pol + ' reads ' + $got + ', not ' + $k.want + '. The write was accepted and dropped. Stopping.')
            $stopped = $id
            break
        }

        if (Acct-Broken $st) {
            Info ('      account looks unusable after ' + $id + ' => ROLLING BACK ' + $k.adsi + ' to ' + $k.rollback)
            try {
                $r = New-Dom
                $rv = 0
                if ([int]::TryParse($k.rollback, [ref]$rv)) { $r.Put($k.adsi, $rv) } else { $r.Put($k.adsi, $k.rollback) }
                $r.SetInfo()
                $snapRb = Get-PolSnap ($id.ToLower() + '-rollback') (New-SnapPath ($id.ToLower() + '-rollback'))
                $rbGot = KeyVal $snapRb $k.pol
                $stRb = Get-AcctState ($id + '-rollback')
                if ((Acct-Broken $stRb)) {
                    Note ($id + '-ROLLBACK-FAILED: ' + $k.adsi + ' was restored to ' + $k.rollback + ' but the account STILL reads unusable (Enabled=' + $stRb.enabled + ' adsiPasswordExpired=' + $stRb.pexpired + ' PasswordExpires=' + $stRb.pexp + '). MANUAL ATTENTION REQUIRED on ' + $Acct + ' before any further work.')
                } else {
                    Note ($id + '-ROLLED-BACK: the account is usable again, ' + $k.pol + ' restored to ' + $rbGot + '. The knob was rejected by the box, not by the value range.')
                }
            } catch {
                Note ($id + '-ROLLBACK-THREW: ' + (SafeStr (Flat ([string]$_.Exception.Message) 180)) + ' => MANUAL ATTENTION REQUIRED: ' + $k.adsi + ' may still hold ' + $k.want + '.')
            }
            $stopped = $id
            break
        }

        $applied++
        Note ($id + '-APPLIED: ' + $k.pol + ' = ' + $got + ' confirmed by an independent secedit export, account still Enabled/PasswordExpired=0.')
    }
    Info ('    appliedKnobs=' + $applied + ' of ' + $Knobs.Count + $(if ($stopped) { ' stoppedAt=' + $stopped } else { '' }))
}

# ------------------------------------------------------------------ 4 AFTER
Write-Host ''
Step '[4/5] AFTER: full nine-key snapshot, untouched-key assertions, account integrity, 4739 trail'
$snapAfter = Get-PolSnap 'after' (New-SnapPath 'after')
Show-Snap 'AFTER' $snapAfter
[void](Show-NetAccounts 'AFTER')
$stAfter = Get-AcctState 'AFTER'

if ($snapBefore.ok -and $snapAfter.ok) {
    foreach ($k in $MustNotMove.Keys) {
        $b = KeyVal $snapBefore $k
        $a = KeyVal $snapAfter $k
        $want = [string]$MustNotMove[$k]
        if ($a -eq $b -and $a -eq $want) {
            Info ('      UNTOUCHED-OK  ' + $k + ' = ' + $a)
        } else {
            Note ('UNTOUCHED-VIOLATION: ' + $k + ' moved ' + $b + ' -> ' + $a + ' (must stay ' + $want + '). This write touched something it was not authorized to touch.')
        }
    }
    foreach ($pair in @(@('MinimumPasswordLength', '14'), @('PasswordHistorySize', '5'), @('MaximumPasswordAge', '-1'))) {
        $a = KeyVal $snapAfter $pair[0]
        if ($a -eq $pair[1]) { Note ('TARGET-MET: ' + $pair[0] + ' = ' + $a) }
        else { Note ('TARGET-NOT-MET: ' + $pair[0] + ' = ' + $a + ' (authorized target ' + $pair[1] + ')') }
    }
} else {
    Note ('AFTER-ASSERTIONS-UNKNOWN: a snapshot could not be produced (before.ok=' + $snapBefore.ok + ' after.ok=' + $snapAfter.ok + '), so no key is claimed met or unmet. Fail-closed.')
}

if ($stBefore.pls -ne $StepA_PLS) {
    Note ('BEFORE-DRIFT: PasswordLastSet read ' + $stBefore.pls + ', Step A measured ' + $StepA_PLS + '. The box moved between runs; treat every baseline comparison above with care.')
}
if ($stAfter.pls -eq $stBefore.pls -and $stBefore.pls -ne '<unreadable>') {
    Note ('ACCOUNT-INTACT: PasswordLastSet unchanged at ' + $stAfter.pls + ' => this run never rewrote a password.')
} else {
    Note ('ACCOUNT-CHANGED: PasswordLastSet moved ' + $stBefore.pls + ' -> ' + $stAfter.pls + '. This script contains no password write, so investigate what else touched ' + $Acct + '.')
}
if (-not (Acct-Broken $stAfter)) {
    Note ('LOGON-SAFE: ' + $Acct + ' Enabled=' + $stAfter.enabled + ' adsiPasswordExpired=' + $stAfter.pexpired + ' PasswordExpires=' + $stAfter.pexp + ' => still able to log on.')
} else {
    Note ('LOGON-RISK: ' + $Acct + ' Enabled=' + $stAfter.enabled + ' adsiPasswordExpired=' + $stAfter.pexpired + ' PasswordExpires=' + $stAfter.pexp + ' => MANUAL ATTENTION REQUIRED before this box can be logged into.')
}

$ev4739 = @()
$evReal = $false
try {
    $ev4739 = @(Get-WinEvent -FilterHashtable @{ LogName = 'Security'; Id = 4739; StartTime = $Now } -ErrorAction Stop | Where-Object { $_ })
    $evReal = $true
} catch {
    $m = Flat ([string]$_.Exception.Message) 160
    # Get-WinEvent throws for a genuine zero on a zh-CN build; the wording is rebuilt from code
    # points so this file stays pure ASCII.
    $cnNoMatch = [string]::Join('', [char[]]@(0x627E, 0x4E0D, 0x5230, 0x4EFB, 0x4F55, 0x4E0E, 0x6307, 0x5B9A, 0x7684, 0x9009, 0x62E9, 0x6761, 0x4EF6, 0x5339, 0x914D, 0x7684, 0x4E8B, 0x4EF6))
    if ($m -match ('(?i)(No events were found that match the specified selection criteria|' + [regex]::Escape($cnNoMatch) + ')')) { $evReal = $true }
    else { Info ('    Get-WinEvent 4739 FAILED :: ' + (SafeStr $m) + ' => UNKNOWN, not 0') }
}
if ($evReal) {
    Info ('    Security 4739 (domain policy changed) since script start = ' + $ev4739.Count)
    foreach ($e in @($ev4739 | Select-Object -First 6)) {
        try {
            $ps = @($e.Properties)
            $chg = ''
            if ($ps.Count -gt 4) { $chg = [string]$ps[4].Value }
            Info ('      ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' changedField=' + (SafeStr (Flat $chg 90)))
        } catch { Info ('      ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId) }
    }
    if ($ev4739.Count -gt 0) {
        Note ('LSA-REACHED: ' + $ev4739.Count + ' x 4739 since start, so unlike the secedit run at 22:18 (zero 4739) these writes really did reach the SAM. If audit policy for this subcategory is off the count can be 0 without meaning failure, so the secedit read-backs above remain the authoritative verdict.')
    } else {
        Note ('NO-4739: zero domain-policy-change events since start. Either this subcategory is not audited, or the writes did not reach the SAM. The independent secedit read-backs in [3/5] and [4/5] decide the verdict, not this counter.')
    }
} else {
    Note ('EV-4739-UNKNOWN: the audit trail could not be queried.')
}

# ------------------------------------------------------------------ 5 cleanup
Step '[5/5] Temp file cleanup'
foreach ($p in $Tmp) {
    if (Test-Path -LiteralPath $p) {
        try { Remove-Item -LiteralPath $p -Force; Info ('    removed ' + $p) } catch { Info ('    COULD NOT REMOVE ' + $p + ' :: ' + (Flat ([string]$_.Exception.Message) 80)) }
    }
}
Info ('    (these held policy integers only, never a credential)')

Write-Host ''
Step 'FINDINGS'
if ($Findings.Count -eq 0) { Info '    <none>' }
foreach ($f in $Findings) { Write-Host ('    * ' + $f) }
Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'PWPOLC8147-DONE'
