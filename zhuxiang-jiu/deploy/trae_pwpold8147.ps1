# Step B, fourth attempt: tighten the local password policy on 8.147.66.237 (zyjiu.com).
# Sentinel: PWPOLD8147-DONE
#
# WHY A FOURTH SCRIPT. Three write paths are dead; this is the only route never tried with correct
# syntax. Full forensics stay in the predecessor headers on disk (trae_pwpolb28147.ps1 for attempts
# 1-2, trae_pwpolc8147.ps1 for attempt 3); only what a decision below depends on is repeated.
#   attempt 1  net accounts /minpwlen:14 /uniquepw:5 /maxpwage:0 -> exit 2 / NET HELPMSG 3952,
#     REJECTED ATOMICALLY: `net help accounts` documents /MAXPWAGE as 1-999 or UNLIMITED, so :0 is
#     out of range and net.exe validates the whole line before applying any of it -- one bad token
#     killed the two good ones (the 3952 text naming /MINPWLEN pointed at the wrong knob).
#     ==> "never expire" is /maxpwage:UNLIMITED, NEVER TESTED ON THIS BOX. That is what [2/5] tests.
#   attempt 2  secedit /configure, INF MaximumPasswordAge = -1 -> exit 0 and "task completed
#     successfully" 63/63, but wrote NOTHING: the independent AFTER export had all nine keys
#     byte-identical to BEFORE and Security 4739 counted zero for the whole window. Registry.pol is
#     absent under both hives and gpresult reports zero applied GPOs, so nothing reverted a write
#     either -- it never reached the SAM. secedit dropped [SystemAccess] and lied. Do not retry.
#   attempt 3  ADSI WinNT, one knob per fresh binding (t-wl072t0byoyoikg / t-wl072t1lim9chds) ->
#     appliedKnobs=0 of 3, twice. STRUCTURALLY DEAD: WinNT://IZXBE4D0SOWNATZ binds with
#     schemaClass=Computer / propertyCount=7, and in the WinNT schema the password-policy attributes
#     live on the Domain class (IADsDomain), NOT on Computer -- a WORKGROUP box has no Domain object
#     to bind to, so no retry makes them appear. That run also never primed the cache: .psbase
#     .GetInfo() threw 0x80131501 (.psbase yields the member set in PS 5.1) and unprimed Get() then
#     threw 0x8000500D E_ADS_PROPERTY_NOT_FOUND -- Get() is a CACHE READ, never a support test.
#     [1/5] re-runs that enumeration with the corrected call purely to pin the conclusion as
#     measured fact; it writes nothing and gates nothing.
#   Physically ruled out too: secpol.msc / gpedit.msc. CORECHK8147 measured InstallationType =
#     "Server Core" with explorer.exe ABSENT and mmc.exe ABSENT -- a .msc is only a document, and
#     with no mmc host and no desktop session there is nothing to open it.
#
# MECHANISM, CHOSEN BY THE USER: `net accounts`, ONE KEY PER COMMAND LINE, with an independent
# secedit /export read-back after each. Three separate invocations:
#     1) net accounts /maxpwage:UNLIMITED -> secedit MaximumPasswordAge    42 -> -1
#     2) net accounts /minpwlen:14        -> secedit MinimumPasswordLength  0 -> 14
#     3) net accounts /uniquepw:5         -> secedit PasswordHistorySize    0 -> 5
# A single-key command line is atomic in itself, so a rejection can no longer be ambiguous about
# which knob caused it -- the failure is pinned to exactly one key by construction. /uniquepw runs
# LAST because it is the one most likely refused while MinimumPasswordAge is 0.
#
# ROLLBACK VALUES, AND WHY THEY CANNOT MISFIRE. Attempt 3 exposed a real hazard: secedit reports
# MaximumPasswordAge in DAYS (42) while WinNT may encode MaxPasswordAge in SECONDS (3628800), so
# feeding a secedit number back through a different writer could have set a 42-SECOND lifetime and
# expired the account on the spot -- a lockout caused by my own rollback. Every rollback value here
# is read from the SAME tool that writes it: `net accounts` positional output in [1/5], cross-
# checked against the BEFORE secedit snapshot. Both wrap NetUserModalsGet, so both speak days and
# counts and no unit conversion happens anywhere in this file. Expected rollback set:
# /maxpwage:42, /minpwlen:0, /uniquepw:0. If the two sources disagree, that knob is declared
# UNSAFE-TO-ROLLBACK and is NOT written at all (fail-closed).
#
# WHAT IS AUTHORIZED (user): "min length 0->14, enable history" plus the explicit choice "change to
# never expire". Three knobs and nothing else. MinimumPasswordAge is NOT authorized. SAM commonly
# refuses a non-zero password history while the minimum password age is 0; the user was asked twice
# and chose "stop and ask me, do not add it yourself". So if /uniquepw:5 is refused this script
# STOPS, prints the exact exit code and net.exe output, changes nothing further, and leaves the
# decision to the user. It never writes /minpwage on its own initiative.
#
# DELIBERATELY UNTOUCHED, asserted in [4/5]: MinimumPasswordAge stays 0, LockoutBadCount /
# LockoutDuration / ResetLockoutCount stay literally 10/10/10, ForceLogoffWhenHourExpire stays 0,
# ClearTextPassword stays 0. No account is created, renamed, enabled, disabled, unlocked or
# re-passworded; no service, scheduled task, firewall rule, GPO, Registry.pol or file outside
# $env:TEMP is touched. The Administrator password value is never read, printed or transmitted.
#
# WHY THIS CANNOT LOCK ANYONE OUT: password policy is never validated against existing passwords.
# The 24-character password set at 21:08:48 stays valid; a new minimum binds only the NEXT change.
# The one genuine hazard is a botched max-age write expiring the account, so three guards: account
# state (Enabled, PasswordExpires, and the authoritative adsi PasswordExpired bit) is re-read after
# EVERY knob; the max-age target accepts only -1 or 0; and the instant the account reads unusable,
# every knob applied so far is rolled back in reverse order with `net accounts` and re-verified.
#
# ROLLBACK POLICY, stated plainly:
#   * a knob REJECTED or detected as NOOP -> STOP. Knobs already applied stay applied (each is
#     independently authorized and verified). No retry, no substitute value, no companion knob.
#   * the ACCOUNT reads unusable -> roll back ALL applied knobs in reverse order, then re-verify.
#     The only case reverting authorized work: being locked out outranks every policy improvement.
#
# Fail-closed (security hard rules 2.3): a knob whose read-back cannot be produced is reported
# UNKNOWN, never PASS. net.exe's own "command completed successfully" is never trusted as the
# verdict -- the independent secedit export is. Temp files: secedit snapshots under $env:TEMP
# holding policy integers only, all deleted in the same run. No secrets in this file or its output.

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
# Mask before anything reaches stdout. Policy integers are not secrets, but net.exe error text can
# carry a path or a connection fragment, so every foreign string goes through this.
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
# secedit exports are UTF-16LE; net.exe output is OEM/ANSI. Sniff the BOM, never assume.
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
# Walk the whole inner-exception chain for a code. Reporting only the outer message is how
# attempt 1 lost its diagnosis. Masked to 32 bits: earlier runs printed 0xFFFFFFFF8000500D,
# a sign-extension artifact that hurt readability (probe defect 13).
function HrOf($ex) {
    $e = $ex
    $best = ''
    while ($null -ne $e) {
        try {
            if ($e -is [Runtime.InteropServices.COMException]) {
                $ec = [int64]$e.ErrorCode
                if ($ec -ne 0) { $best = ('0x{0:X8}' -f ($ec -band 0xFFFFFFFF)) }
            }
        } catch { }
        if ($best -eq '') {
            try {
                $h = [int64]$e.HResult
                if ($h -ne 0) { $best = ('0x{0:X8}' -f ($h -band 0xFFFFFFFF)) }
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
    $p = Join-Path ([string]$env:TEMP) ('pwpol4-' + $tag + '-' + $stamp + '.inf')
    $script:Tmp += $p
    return $p
}

Write-Host ('probe=PWPOLD8147 step=B-attempt4 mode=WRITES-PASSWORD-POLICY-ONLY target=' + $Acct)
Write-Host ('now=' + (FmtDate $Now) + ' host=' + $env:COMPUTERNAME)
Write-Host ('mechanism=net accounts, ONE KEY PER COMMAND LINE, independent secedit read-back after each')
Write-Host ('intendedChange=MaximumPasswordAge 42d->never, MinimumPasswordLength 0->14, PasswordHistorySize 0->5')
Write-Host ('failPolicy=stop on first rejected key, keep verified keys, roll back everything only if the account breaks, never write MinimumPasswordAge')

# ------------------------------------------------------------------ policy snapshot
function Get-PolSnap([string]$tag, [string]$outPath) {
    $snap = @{ ok = $false; keys = @{}; n = 0 }
    $out = & secedit.exe /export /cfg $outPath /areas SECURITYPOLICY 2>&1
    if (-not (Test-Path -LiteralPath $outPath)) {
        Info ('    secedit /export [' + $tag + '] produced no file :: ' + (SafeStr (Flat ([string]::Join(' ', @($out))) 160)))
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
# Takes the SNAPSHOT OBJECT, not its .keys hashtable. Attempt 3 nearly shipped the wrong signature;
# trae_pwpolb28147.ps1 uses KeyVal($keys,$k) and copying across files would have failed silently.
function KeyVal($snap, [string]$k) {
    if ($null -ne $snap -and $snap.ok -and $snap.keys.Contains($k)) { return [string]$snap.keys[$k] }
    return '<absent>'
}
# Printed verbatim with an index. NO CJK literal matching anywhere in this script: a Chinese string
# baked into a file PS 5.1 decodes as GBK arrives as mojibake and then silently stops matching --
# a false negative with no error (probe defect 6). Humans read the labels; the code reads positions.
function Show-NetAccounts([string]$tag) {
    $ls = @(net accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ('    ' + $tag + ' net accounts lines=' + $ls.Count)
    for ($i = 0; $i -lt $ls.Count; $i++) { Info ('      ' + $tag + '[' + $i + '] ' + (SafeStr $ls[$i].Trim())) }
    return $ls
}
# `net accounts` field ORDER is fixed across locales; only the labels are localised. Measured on
# this zh-CN box: [0] force-logoff [1] min age [2] max age [3] min length [4] history
# [5] lockout threshold [6] lockout duration [7] lockout window [8] role [9] completion line.
# Values are taken after the LAST colon, so a localised label can never break the parse.
function Parse-NetAcct($lines) {
    $m = @{}
    for ($i = 0; $i -lt @($lines).Count; $i++) {
        $t = [string]$lines[$i]
        $mm = [regex]::Match($t, ':\s*(.+?)\s*$')
        if ($mm.Success) { $m[$i] = $mm.Groups[1].Value.Trim() } else { $m[$i] = '<no-colon>' }
    }
    return $m
}
function NaField($naMap, [int]$idx) {
    if ($null -ne $naMap -and $naMap.ContainsKey($idx)) { return (SafeStr ([string]$naMap[$idx])) }
    return '<missing-line>'
}
function Get-AcctState([string]$tag) {
    $st = @{ enabled = '<unreadable>'; pls = '<unreadable>'; pexp = '<unreadable>'; pexpired = '<unreadable>'; ok = $false; rawPexp = $null }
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
# True when the account looks unusable. Unknown reads are treated as NOT safe (fail-closed).
function Acct-Broken($st) {
    if (-not $st.ok) { return $true }
    if ([string]$st.enabled -ne 'True') { return $true }
    if ([string]$st.pexpired -ne '0') { return $true }
    try { if ($null -ne $st.rawPexp -and [datetime]$st.rawPexp -lt (Get-Date)) { return $true } } catch { }
    return $false
}

# ------------------------------------------------------------------ 1 BEFORE
Step '[1/5] BEFORE: live policy, account state, rollback source, and the ADSI verdict for the record'
$snapBefore = Get-PolSnap 'before' (New-SnapPath 'before')
Show-Snap 'BEFORE' $snapBefore
$naBefore = @(Show-NetAccounts 'BEFORE')
$naMapBefore = Parse-NetAcct $naBefore
$stBefore = Get-AcctState 'BEFORE'

# Read-only: `net help accounts` states the legal range for each switch. Printed verbatim so the
# UNLIMITED spelling is confirmed from the box itself rather than from my memory of the docs --
# misremembering that range is exactly what killed attempt 1.
Info '    net help accounts (verbatim, read-only):'
$nah = @(net help accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
for ($i = 0; $i -lt $nah.Count; $i++) { Info ('      help[' + $i + '] ' + (SafeStr $nah[$i].Trim())) }
$unlHit = @($nah | Where-Object { $_ -match '(?i)UNLIMITED' }).Count
Info ('    UNLIMITED token present in help text: ' + $(if ($unlHit -gt 0) { 'YES (' + $unlHit + ' line(s))' } else { 'NO' }) + ' => DIAGNOSTIC ONLY. Localised help wording is never used as a gate; the secedit read-back in [3/5] is the verdict.')

# Read-only: pin the ADSI conclusion as measured fact, with GetInfo() called correctly this time.
# Nothing below gates the write path. Attempt 3 proved the WinNT provider cannot carry these
# attributes on a WORKGROUP box; this block exists so the record shows the corrected call.
try {
    $d = $null
    try { $d = New-Object System.DirectoryServices.DirectoryEntry('WinNT://' + $env:COMPUTERNAME) } catch { $d = [ADSI]('WinNT://' + $env:COMPUTERNAME) }
    try {
        # NOT $d.psbase.GetInfo(): .psbase returns a PSInternalMemberSet in PS 5.1 and throws
        # 0x80131501 "does not contain a method named GetInfo" (probe defect 10).
        $d.GetInfo()
        Info '    ADSI GetInfo() returned; property cache primed'
    } catch {
        Info ('    ADSI GetInfo() threw :: hr=' + (HrOf $_.Exception) + ' ' + (MsgOf $_.Exception))
    }
    $names = @()
    try { $names = @($d.Properties.PropertyNames | ForEach-Object { [string]$_ }) } catch { }
    Info ('    ADSI WinNT://' + $env:COMPUTERNAME + ' schemaClass=' + $d.SchemaClassName + ' propertyCount=' + $names.Count)
    foreach ($n in ($names | Sort-Object)) {
        $v = '<unreadable>'
        try { $v = [string]$d.Properties[$n].Value } catch { $v = ('<err ' + (Flat ([string]$_.Exception.Message) 40) + '>') }
        Info ('      adsi.' + $n + ' = ' + (SafeStr $v))
    }
    foreach ($pn in @('MinPasswordLength', 'PasswordHistoryLength', 'MaxPasswordAge')) {
        try {
            $pv = [string]$d.Get($pn)
            Info ('      adsi.Get(' + $pn + ') = ' + (SafeStr $pv) + '  <= unexpectedly readable')
        } catch {
            Info ('      adsi.Get(' + $pn + ') THREW hr=' + (HrOf $_.Exception) + ' ' + (MsgOf $_.Exception))
        }
    }
    if ($names.Count -le 8) {
        Note ('ADSI-CONFIRMED-UNUSABLE: WinNT://' + $env:COMPUTERNAME + ' binds as schemaClass=' + $d.SchemaClassName + ' with only ' + $names.Count + ' intrinsic Computer properties and none of the password-policy attributes, even after a successful GetInfo(). Those attributes live on the WinNT Domain class, which a WORKGROUP box does not expose. Attempt 3 was not a script bug; the provider genuinely cannot carry this write. Route abandoned for good.')
    }
} catch {
    Info ('    ADSI read-only block failed :: ' + (SafeStr (Flat ([string]$_.Exception.Message) 160)) + ' => not fatal, this block gates nothing')
}

if (-not $snapBefore.ok) {
    Note ('ABORT: no BEFORE snapshot could be produced. Writing without a baseline leaves no way to roll back and no way to prove a no-op, so nothing is written.')
} else {

    # ------------------------------------------------------------------ 2 PLAN
    Step '[2/5] PLAN: three single-key net accounts commands, rollback values from the SAME tool'
    $Knobs = @(
        @{ id = 'K1'; opt = 'maxpwage'; arg = 'UNLIMITED'; pol = 'MaximumPasswordAge';    accept = @('-1', '0'); naIdx = 2; label = 'password maximum age 42d -> never expire' },
        @{ id = 'K2'; opt = 'minpwlen'; arg = '14';        pol = 'MinimumPasswordLength'; accept = @('14');      naIdx = 3; label = 'minimum password length 0 -> 14' },
        @{ id = 'K3'; opt = 'uniquepw'; arg = '5';         pol = 'PasswordHistorySize';   accept = @('5');       naIdx = 4; label = 'password history 0 -> 5 (runs LAST: most likely to be refused while MinimumPasswordAge is 0)' }
    )
    foreach ($k in $Knobs) {
        $k.naBefore = NaField $naMapBefore $k.naIdx
        $k.secBefore = KeyVal $snapBefore $k.pol
        $k.rb = ''
        $k.rbSrc = ''
        $k.safe = $false
        $naInt = 0
        $naIsInt = [int]::TryParse(([string]$k.naBefore -replace '^<.*>$', ''), [ref]$naInt)
        $secInt = 0
        $secIsInt = [int]::TryParse([string]$k.secBefore, [ref]$secInt)
        if ($naIsInt -and $secIsInt) {
            if ($naInt -eq $secInt) { $k.rb = [string]$naInt; $k.rbSrc = 'net accounts BEFORE (secedit BEFORE agrees)'; $k.safe = $true }
            else { $k.rbSrc = ('SOURCE DISAGREEMENT net=' + $naInt + ' vs secedit=' + $secInt) }
        } elseif ($naIsInt) { $k.rb = [string]$naInt; $k.rbSrc = 'net accounts BEFORE (secedit value not an integer)'; $k.safe = $true
        } elseif ($secIsInt) { $k.rb = [string]$secInt; $k.rbSrc = ('secedit BEFORE (net accounts read "' + $k.naBefore + '", not an integer -- for the history knob that token means zero)'); $k.safe = $true
        } else { $k.rbSrc = 'neither source yielded an integer' }
        Info ('    ' + $k.id + ' cmd="net accounts /' + $k.opt + ':' + $k.arg + '" -> expect secedit ' + $k.pol + ' in {' + ([string]::Join(',', $k.accept)) + '} | naBefore=' + $k.naBefore + ' | seceditBefore=' + $k.secBefore + ' | rollbackValue=' + $(if ($k.safe) { $k.rb } else { '<UNSAFE>' }) + ' | rollbackSrc=' + $k.rbSrc + ' | ' + $k.label)
        if (-not $k.safe) { Note ($k.id + '-UNSAFE-TO-ROLLBACK: ' + $k.rbSrc + ', so there is no trustworthy value to undo this knob with. It will NOT be written. Fail-closed.') }
    }

    # ------------------------------------------------------------------ 3 APPLY
    Step '[3/5] APPLY: one key per net accounts invocation, independent secedit read-back after each'
    $applied = 0
    $appliedKnobs = @()
    $stopped = ''

    function Invoke-Rollback($knobsToUndo) {
        # Reverse order, same tool, same units. Each undo gets its own independent read-back.
        $arr = @($knobsToUndo)
        [array]::Reverse($arr)
        foreach ($rk in $arr) {
            Info ('      ROLLBACK ' + $rk.id + ' :: net accounts /' + $rk.opt + ':' + $rk.rb)
            $ro = @(& net.exe accounts ('/' + $rk.opt + ':' + $rk.rb) 2>&1 | ForEach-Object { [string]$_ })
            $rec = $LASTEXITCODE
            for ($i = 0; $i -lt $ro.Count; $i++) { Info ('        out[' + $i + '] ' + (SafeStr $ro[$i].Trim())) }
            Info ('        exitCode=' + $rec)
            $rs = Get-PolSnap ($rk.id.ToLower() + '-rollback') (New-SnapPath ($rk.id.ToLower() + '-rollback'))
            Info ('        read-back secedit ' + $rk.pol + ' = ' + (KeyVal $rs $rk.pol) + ' (BEFORE was ' + $rk.secBefore + ')')
        }
    }

    foreach ($k in $Knobs) {
        $id = [string]$k.id
        Write-Host ''
        Info ('---- ' + $id + ' :: net accounts /' + $k.opt + ':' + $k.arg + '  (' + $k.label + ')')

        if (-not $k.safe) {
            Note ($id + '-SKIPPED: no trustworthy rollback value, so this key was never attempted (see UNSAFE-TO-ROLLBACK).')
            $stopped = $id
            break
        }

        $out = @(& net.exe accounts ('/' + $k.opt + ':' + $k.arg) 2>&1 | ForEach-Object { [string]$_ })
        $ec = $LASTEXITCODE
        Info ('      exitCode=' + $ec + ' outLines=' + $out.Count)
        for ($i = 0; $i -lt $out.Count; $i++) { Info ('      out[' + $i + '] ' + (SafeStr $out[$i].Trim())) }
        # net.exe writes its diagnostics to stdout and still returns a code; capture both, and decode
        # any NET HELPMSG nnnn token the same way a human at the console would.
        $joined = [string]::Join(' ', $out)
        $hm = [regex]::Match($joined, 'NET HELPMSG\s+(\d+)')
        if ($hm.Success) {
            $code = [int]$hm.Groups[1].Value
            $hl = @(net helpmsg $code 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
            Info ('      net helpmsg ' + $code + ' => ' + (SafeStr (Flat ([string]::Join(' ', $hl)) 200)))
            Info ('      NOTE: net.exe fills an option name into this generic message and got it wrong in attempt 1 (it blamed /MINPWLEN for a bad /MAXPWAGE). With ONE key per command line the blame can no longer be ambiguous.')
        }

        # Independent read-back. Never trust net.exe's own success signal: secedit printed
        # "task completed successfully" 63/63 at 22:18 and had written nothing at all.
        $snap = Get-PolSnap ($id.ToLower() + '-after') (New-SnapPath ($id.ToLower() + '-after'))
        $got = KeyVal $snap $k.pol
        $naAfter = @(Show-NetAccounts ($id + '-after'))
        $naGot = NaField (Parse-NetAcct $naAfter) $k.naIdx
        Info ('      read-back secedit ' + $k.pol + ' = ' + $got + ' | net accounts field[' + $k.naIdx + '] = ' + $naGot + ' | accepted target set {' + ([string]::Join(',', $k.accept)) + '}')
        $st = Get-AcctState ($id + '-after')

        if ($ec -ne 0) {
            Note ($id + '-REJECTED: net accounts /' + $k.opt + ':' + $k.arg + ' exited ' + $ec + ' :: ' + (SafeStr (Flat $joined 220)) + ' | read-back ' + $k.pol + '=' + $got + '. Because this command line carried exactly ONE key, the rejection is pinned to ' + $k.opt + ' and to nothing else. Stopping here: no retry, no substitute value, no unauthorised companion knob. Knobs already applied stay applied.')
            if ($k.opt -eq 'uniquepw') {
                Note ('K3-NEEDS-DECISION: this is the case the user was warned about. SAM commonly refuses a non-zero password history while MinimumPasswordAge is 0. Per the standing instruction "stop and ask, do not add it yourself", MinimumPasswordAge was NOT touched and the script stops. Decision needed: authorize MinimumPasswordAge 0 -> 1, or drop the history requirement.')
            }
            $stopped = $id
            break
        }

        if (-not $snap.ok) {
            Note ($id + '-UNKNOWN: net accounts exited 0 but no independent secedit read-back could be produced, so the outcome is unverifiable. Fail-closed: UNKNOWN, not PASS. Leaving the value as written and stopping rather than compounding an unverified change.')
            $stopped = $id
            break
        }

        if (@($k.accept) -notcontains $got) {
            # This is the secedit failure mode reproduced under a tool that returns a real exit code.
            Note ($id + '-NOOP: net accounts exited 0 but ' + $k.pol + ' reads ' + $got + ', not one of {' + ([string]::Join(',', $k.accept)) + '} (net accounts field reads ' + $naGot + '). The write was accepted and dropped. Stopping.')
            $stopped = $id
            break
        }

        if (Acct-Broken $st) {
            Note ($id + '-ACCOUNT-BROKE: the write landed (' + $k.pol + '=' + $got + ') but ' + $Acct + ' now reads Enabled=' + $st.enabled + ' adsiPasswordExpired=' + $st.pexpired + ' PasswordExpires=' + $st.pexp + '. Being locked out outranks every policy improvement, so ALL applied knobs are being rolled back in reverse order.')
            $rollbackSet = @($appliedKnobs) + @($k)
            Invoke-Rollback $rollbackSet
            $stRb = Get-AcctState ($id + '-postrollback')
            $snapRb = Get-PolSnap ($id.ToLower() + '-postrollback') (New-SnapPath ($id.ToLower() + '-postrollback'))
            Show-Snap 'POSTROLLBACK' $snapRb
            if (Acct-Broken $stRb) {
                Note ('ROLLBACK-FAILED: the account STILL reads unusable after restoring ' + (@($rollbackSet).Count) + ' knob(s). MANUAL ATTENTION REQUIRED on ' + $Acct + ' before any further work.')
            } else {
                Note ('ROLLED-BACK-OK: the account is usable again (Enabled=' + $stRb.enabled + ' adsiPasswordExpired=' + $stRb.pexpired + ' PasswordExpires=' + $stRb.pexp + '). ' + $id + ' was rejected by the box, not by the value range.')
            }
            $stopped = $id
            break
        }

        $applied++
        $appliedKnobs += , $k
        Note ($id + '-APPLIED: ' + $k.pol + ' = ' + $got + ' confirmed by an independent secedit export (net accounts field agrees: ' + $naGot + '), account still Enabled with adsiPasswordExpired=0.')
    }
    Info ('    appliedKeys=' + $applied + ' of ' + $Knobs.Count + $(if ($stopped) { ' stoppedAt=' + $stopped } else { '' }))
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
        $b = KeyVal $snapBefore $pair[0]
        $a = KeyVal $snapAfter $pair[0]
        if ($a -eq $pair[1]) { Note ('TARGET-MET: ' + $pair[0] + ' ' + $b + ' -> ' + $a) }
        elseif ($a -eq $b) { Note ('TARGET-NOT-MET: ' + $pair[0] + ' still ' + $a + ' (authorized target ' + $pair[1] + ') -- unchanged, so this run neither helped nor harmed this key.') }
        else { Note ('TARGET-PARTIAL: ' + $pair[0] + ' moved ' + $b + ' -> ' + $a + ' but the authorized target is ' + $pair[1] + '. Investigate.') }
    }
    # MaximumPasswordAge "never" may be exported as -1 or 0 depending on build; accept either but
    # say which one appeared, because 0 days would be a very different thing if it were literal.
    $mpa = KeyVal $snapAfter 'MaximumPasswordAge'
    if ($mpa -eq '-1' -or $mpa -eq '0') {
        Note ('MAXAGE-NEVER-CONFIRMED: secedit exports MaximumPasswordAge=' + $mpa + ' and ' + $Acct + ' reads adsiPasswordExpired=' + $stAfter.pexpired + ' with PasswordExpires=' + $stAfter.pexp + '. The "never expire" intent is satisfied and the account did not expire as a side effect.')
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
Info '    (these held policy integers only, never a credential)'

Write-Host ''
Step 'FINDINGS'
if ($Findings.Count -eq 0) { Info '    <none>' }
foreach ($f in $Findings) { Write-Host ('    * ' + $f) }
Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'PWPOLD8147-DONE'
