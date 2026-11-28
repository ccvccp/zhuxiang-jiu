# Step B, second attempt: tighten the local password policy on 8.147.66.237 (zyjiu.com).
# Sentinel: PWPOLB28147-DONE
#
# WHY A SECOND SCRIPT. The first attempt (trae_pwpolb8147.ps1, InvokeId t-wl072spdcpdf9q8)
# used `net accounts /minpwlen:14 /uniquepw:5 /maxpwage:0` and was REJECTED:
#   exitCode=2, "NET HELPMSG 3952", zh-CN text naming the /MINPWLEN option as invalid.
# The AFTER snapshot in that run proved nothing changed at all (all nine policy keys still
# byte-identical to BEFORE), and the account itself was untouched (PasswordLastSet still
# 2026-11-11 21:08:48, Enabled=True, adsi PasswordExpired=0). So the box is exactly where
# Step A left it and there is nothing to roll back.
#
# Two candidate causes, and this script gathers evidence for both instead of guessing:
#   (a) /maxpwage:0 may simply be out of range for `net accounts` (documented day range is
#       1-999; "never" is spelled UNLIM there), and the localised 3952 text may be naming
#       the wrong option;
#   (b) a minpwlen<=maxpwlen or maxpwage>minpwage style cross-field constraint.
# Either way the fix is the same: stop using `net accounts` for the write and use
# `secedit /configure`, which is the supported machine interface for these very settings,
# takes MaximumPasswordAge = -1 as the documented "never expire" value, validates each
# setting independently, and writes a per-setting log we can read back.
#
# WHAT IS AUTHORIZED (user, verbatim): "min length 0->14, enable history" plus the explicit
# choice "change to never expire /maxpwage:0". Those three knobs and nothing else:
#   MinimumPasswordLength 0 -> 14
#   PasswordHistorySize   0 -> 5
#   MaximumPasswordAge   42 -> -1 (unlimited)
# WHAT IS DELIBERATELY NOT TOUCHED, asserted unchanged below: LockoutBadCount /
# LockoutDuration / ResetLockoutCount (must stay literally 10/10/10), MinimumPasswordAge,
# ForceLogoffWhenHourExpire, ClearTextPassword. No account is created, renamed, enabled,
# disabled, unlocked or re-passworded. No service, task, firewall rule or file outside
# $env:TEMP is touched. The Administrator password itself is never read or printed.
#
# WHY THIS CANNOT LOCK ANYONE OUT: password policy is not validated against existing
# passwords. A 24-character password already set stays valid; the new minimum only binds
# the NEXT password change. The one theoretical hazard is that setting MaximumPasswordAge
# to unlimited could surface as a weird PasswordExpires value, so [5/5] re-reads the
# authoritative adsi PasswordExpired bit and AUTO-ROLLS BACK maxpwage if it ever reads 1.
#
# Fail-closed (security hard rules 2.3): if secedit cannot produce a snapshot, the verdict
# is UNKNOWN, never PASS. Files written: three throwaways under $env:TEMP (.inf/.sdb/.log),
# all deleted in the same run; they hold policy integers only, no secrets.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct = 'Administrator'
$Now = Get-Date
$Findings = New-Object System.Collections.ArrayList

# Step A measured values; these MUST be identical after the policy write.
$StepA_PLS = '2026-11-11 21:08:48'
$Keys = @('MinimumPasswordLength', 'PasswordHistorySize', 'MaximumPasswordAge', 'MinimumPasswordAge',
    'LockoutBadCount', 'LockoutDuration', 'ResetLockoutCount', 'ForceLogoffWhenHourExpire',
    'ClearTextPassword')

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
function Mask([string]$s) {
    return [regex]::Replace([string]$s, '(?i)(jwt_secret|secret|password|passwd|pwd|token|api_key|apikey|access_key|accesskey|authorization)(\s*[=:]\s*)([^\s,;"]+)', '$1$2<MASKED>')
}
function SafeStr([string]$s) {
    $t = Mask $s
    if ($t -match '(?i)(secret|password|passwd|token|api_key|apikey|access_key|authorization)') {
        return ('<REDACTED len=' + ([string]$s).Length + ' fp=' + (Get-Sha16 $s) + '>')
    }
    return $t
}
# secedit logs are UTF-16LE; `net help` output is OEM/ANSI. Sniff the BOM, never assume.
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

$stamp = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$InfPath = Join-Path ([string]$env:TEMP) ('pwpol2-' + $stamp + '.inf')
$DbPath = Join-Path ([string]$env:TEMP) ('pwpol2-' + $stamp + '.sdb')
$LogPath = Join-Path ([string]$env:TEMP) ('pwpol2-' + $stamp + '.log')
$SnapBefore = Join-Path ([string]$env:TEMP) ('pwpol2-snap-before-' + $stamp + '.inf')
$SnapAfter = Join-Path ([string]$env:TEMP) ('pwpol2-snap-after-' + $stamp + '.inf')

Write-Host ('probe=PWPOLB28147 step=B-retry mode=WRITES-PASSWORD-POLICY-ONLY target=' + $Acct)
Write-Host ('now=' + (FmtDate $Now))
Write-Host ('intendedChange=MinimumPasswordLength 0->14, PasswordHistorySize 0->5, MaximumPasswordAge 42d->unlimited(-1)')
Write-Host ('mechanism=secedit /configure (net accounts rejected the same intent with NET HELPMSG 3952)')

# ------------------------------------------------------------------ snapshot helper
function Get-PolSnap([string]$tag, [string]$outPath) {
    $snap = @{ ok = $false; keys = @{}; n = 0 }
    $out = & secedit.exe /export /cfg $outPath /areas SECURITYPOLICY 2>&1
    if (-not (Test-Path -LiteralPath $outPath)) {
        Info ('    secedit /export [' + $tag + '] produced no file :: ' + (Flat ([string]($out -join ' ')) 160))
        Info ('    => policy assertions for ' + $tag + ' will be UNKNOWN, never PASS')
        return $snap
    }
    foreach ($line in @(Read-TextAuto $outPath)) {
        $mm = [regex]::Match([string]$line, '^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$')
        if ($mm.Success) { $snap.keys[$mm.Groups[1].Value] = $mm.Groups[2].Value }
    }
    $snap.n = $snap.keys.Count
    Info ('    secedit snapshot [' + $tag + '] parsedKeys=' + $snap.n + ' tmp=' + $outPath)
    if ($snap.n -eq 0) { return $snap }   # fail-closed
    $snap.ok = $true
    return $snap
}
function Show-Snap([string]$tag, $snap) {
    if (-not $snap.ok) { Info ('      ' + $tag + '.* = <UNAVAILABLE>') ; return }
    foreach ($k in $Keys) {
        $v = '<absent>'
        if ($snap.keys.Contains($k)) { $v = [string]$snap.keys[$k] }
        Info ('      ' + $tag + '.' + $k + ' = ' + $v)
    }
}
function KeyVal($keys, [string]$k) {
    if ($null -ne $keys -and $keys.Contains($k)) { return [string]$keys[$k] }
    return '<absent>'
}
function Show-NetAccounts([string]$tag) {
    # printed verbatim with an index. NO CJK literal matching anywhere in this script:
    # a Chinese string baked into a file that PS 5.1 decodes as GBK arrives as mojibake and
    # then silently stops matching (false negative, no error). Humans read the labels.
    $ls = @(net accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ('    ' + $tag + ' net accounts lines=' + $ls.Count)
    for ($i = 0; $i -lt $ls.Count; $i++) { Info ('      ' + $tag + '[' + $i + '] ' + $ls[$i].Trim()) }
    return $ls
}
function Get-AcctState([string]$tag) {
    $st = @{ enabled = '<unreadable>'; pls = '<unreadable>'; pexp = '<unreadable>'; pexpired = '<unreadable>' }
    try {
        $u = Get-LocalUser -Name $Acct -ErrorAction Stop
        $st.enabled = [string]$u.Enabled
        $st.pls = FmtDate $u.PasswordLastSet
        $st.pexp = FmtDate $u.PasswordExpires
    } catch { Info ('    Get-LocalUser [' + $tag + '] FAILED :: ' + (Flat ([string]$_.Exception.Message) 140)) }
    try {
        $ad = [ADSI]('WinNT://./' + $Acct)
        $st.pexpired = [string]$ad.Get('PasswordExpired')
    } catch { Info ('    adsi PasswordExpired [' + $tag + '] FAILED :: ' + (Flat ([string]$_.Exception.Message) 100)) }
    Info ('    ' + $tag + ' ' + $Acct + ': Enabled=' + $st.enabled + ' PasswordLastSet=' + $st.pls + ' PasswordExpires=' + $st.pexp + ' adsiPasswordExpired=' + $st.pexpired)
    return $st
}

# ------------------------------------------------------------------ 1 BEFORE
Step '[1/5] BEFORE snapshot'
$before = Get-PolSnap 'before' $SnapBefore
Show-Snap 'BEFORE' $before
$naBefore = Show-NetAccounts 'BEFORE'
$stBefore = Get-AcctState 'BEFORE'

# ------------------------------------------------------------------ 2 APPLY
Step '[2/5] APPLY via secedit /configure'
$infText = '[Unicode]' + "`r`n" +
'Unicode=yes' + "`r`n" +
'[SystemAccess]' + "`r`n" +
'MinimumPasswordLength = 14' + "`r`n" +
'PasswordHistorySize = 5' + "`r`n" +
'MaximumPasswordAge = -1' + "`r`n" +
'[Version]' + "`r`n" +
'signature="$CHICAGO$"' + "`r`n" +
'Revision=1' + "`r`n"
try {
    [IO.File]::WriteAllText($InfPath, $infText, [Text.Encoding]::Unicode)
    Info ('    template written: ' + $InfPath + ' bytes=' + ((Get-Item -LiteralPath $InfPath).Length))
    foreach ($l in @($infText -split "`r`n")) { if ($l.Trim() -ne '') { Info ('      INF| ' + $l) } }
} catch { Note ('TEMPLATE-WRITE-FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + ' => nothing was applied') }

$cfgExit = -1
if (Test-Path -LiteralPath $InfPath) {
    $cfgOut = & secedit.exe /configure /db $DbPath /cfg $InfPath /log $LogPath /quiet 2>&1
    $cfgExit = $LASTEXITCODE
    Info ('    secedit /configure exitCode=' + $cfgExit + ' outLines=' + @($cfgOut).Count)
    foreach ($o in @($cfgOut)) { $t = Flat ([string]$o) 200; if ($t -ne '') { Info ('      out: ' + (SafeStr $t)) } }
    if ($cfgExit -eq 0) { Note 'APPLY-OK: secedit /configure returned exit code 0' }
    else { Note ('APPLY-REPORTED-FAILURE: secedit /configure returned exit code ' + $cfgExit + ' => the AFTER snapshot and its log below decide what really landed; nothing is assumed') }
}

# secedit log: per-setting results. Printed with index; labels are localised, we do not parse them.
$logLines = @(Read-TextAuto $LogPath)
Info ('    secedit log lines=' + $logLines.Count + ' path=' + $LogPath)
$cap = [Math]::Min($logLines.Count, 120)
for ($i = 0; $i -lt $cap; $i++) {
    $t = [string]$logLines[$i]
    if ($t.Trim() -ne '') { Info ('      LOG[' + $i + '] ' + (SafeStr (Flat $t 220))) }
}
if ($logLines.Count -gt $cap) { Info ('      LOG ... ' + ($logLines.Count - $cap) + ' more lines suppressed') }

# ------------------------------------------------------------------ 3 AFTER
Step '[3/5] AFTER snapshot'
$after = Get-PolSnap 'after' $SnapAfter
Show-Snap 'AFTER' $after
$naAfter = Show-NetAccounts 'AFTER'
$stAfter = Get-AcctState 'AFTER'

# ------------------------------------------------------------------ 4 assertions
Step '[4/5] assertions (secedit keys are language-independent, so these are machine-checkable)'
if (-not $before.ok -or -not $after.ok) {
    Note ('VERDICT-B UNKNOWN: secedit snapshot unavailable (before.ok=' + $before.ok + ' after.ok=' + $after.ok + ') => refusing to claim PASS. Re-check with secedit /analyze or the console.')
} else {
    $b1a = KeyVal $before.keys 'MinimumPasswordLength'; $b1b = KeyVal $after.keys 'MinimumPasswordLength'
    Info ('    B1-minpwlen: ' + $b1a + ' -> ' + $b1b + ' (want 14)')
    if ($b1b -eq '14') { Note 'ASSERT B1-minpwlen PASS: MinimumPasswordLength=14' }
    else { Note ('ASSERT B1-minpwlen FAIL: MinimumPasswordLength=' + $b1b + ' expected 14') }

    $b2a = KeyVal $before.keys 'PasswordHistorySize'; $b2b = KeyVal $after.keys 'PasswordHistorySize'
    Info ('    B2-uniquepw: ' + $b2a + ' -> ' + $b2b + ' (want 5)')
    if ($b2b -eq '5') { Note 'ASSERT B2-uniquepw PASS: PasswordHistorySize=5' }
    else { Note ('ASSERT B2-uniquepw FAIL: PasswordHistorySize=' + $b2b + ' expected 5') }

    $b3a = KeyVal $before.keys 'MaximumPasswordAge'; $b3b = KeyVal $after.keys 'MaximumPasswordAge'
    Info ('    B3-maxpwage-unlimited: ' + $b3a + ' -> ' + $b3b + ' (want -1)')
    if ($b3b -eq '-1') {
        Note 'ASSERT B3-maxpwage-unlimited PASS: MaximumPasswordAge=-1 => passwords never expire; this is the knob that removes the 2026-12-23 re-lockout'
    } elseif ($b3b -eq '0' -or $b3b -eq '<absent>') {
        Note ('ASSERT B3-maxpwage-unlimited PASS-equivalent: MaximumPasswordAge=' + $b3b + ' also means unlimited on some builds. Human must confirm against the AFTER net accounts lines above.')
    } else {
        Note ('ASSERT B3-maxpwage-unlimited FAIL: MaximumPasswordAge=' + $b3b + ' expected -1 => the password will expire again on ' + $stAfter.pexp)
    }

    foreach ($pair in @(@('B4-lockoutThreshold', 'LockoutBadCount'), @('B5-lockoutDuration', 'LockoutDuration'),
            @('B6-lockoutWindow', 'ResetLockoutCount'), @('B7-minpwage', 'MinimumPasswordAge'),
            @('B8-forceLogoff', 'ForceLogoffWhenHourExpire'), @('B9-clearText', 'ClearTextPassword'))) {
        $va = KeyVal $before.keys $pair[1]; $vb = KeyVal $after.keys $pair[1]
        if ($va -eq $vb) { Note ('ASSERT ' + $pair[0] + ' PASS-untouched: ' + $pair[1] + ' still ' + $vb) }
        else { Note ('ASSERT ' + $pair[0] + ' FAIL: ' + $pair[1] + ' moved ' + $va + ' -> ' + $vb + ' but this value was NOT in scope') }
    }
    $l1 = KeyVal $after.keys 'LockoutBadCount'; $l2 = KeyVal $after.keys 'LockoutDuration'; $l3 = KeyVal $after.keys 'ResetLockoutCount'
    if ($l1 -eq '10' -and $l2 -eq '10' -and $l3 -eq '10') {
        Note 'ASSERT B456-literal PASS: lockout policy still reads 10 / 10 / 10 exactly as before'
    } else {
        Note ('ASSERT B456-literal FAIL: lockout policy reads ' + $l1 + ' / ' + $l2 + ' / ' + $l3 + ' expected 10 / 10 / 10')
    }
}

# ------------------------------------------------------------------ 5 collateral + fail-safe
Step '[5/5] collateral check on the credential + fail-safe'
if ($stAfter.pls -eq $StepA_PLS -and $stBefore.pls -eq $StepA_PLS) {
    Note ('VERDICT-B-pwd PASS: PasswordLastSet is still ' + $StepA_PLS + ' => the policy write did not touch the password itself')
} else {
    Note ('VERDICT-B-pwd CHECK: PasswordLastSet before=' + $stBefore.pls + ' after=' + $stAfter.pls + ' stepA=' + $StepA_PLS + ' => this script never writes a password, so investigate before trusting anything else')
}
if ($stAfter.enabled -eq 'True') { Note 'VERDICT-B-enabled PASS: account still Enabled=True' }
else { Note ('VERDICT-B-enabled FAIL: Enabled=' + $stAfter.enabled) }

if ($stAfter.pexpired -eq '0') {
    Note ('VERDICT-B-nla PASS: adsi PasswordExpired is still 0, so NLA can complete a logon. PasswordExpires now reads ' + $stAfter.pexp + ' (was ' + $stBefore.pexp + '); with MaximumPasswordAge=unlimited a null or non-future value here means "never", not "expired" -- PasswordExpired=0 is the authoritative bit.')
} elseif ($stAfter.pexpired -eq '<unreadable>') {
    Note 'VERDICT-B-nla UNKNOWN: adsi PasswordExpired could not be read => verify by console VNC before assuming the logon path is healthy'
} else {
    Note ('VERDICT-B-nla FAIL: adsi PasswordExpired flipped to ' + $stAfter.pexpired + ' => AUTO-ROLLBACK of maxpwage starting now')
    $oldMax = KeyVal $before.keys 'MaximumPasswordAge'
    if ($oldMax -notmatch '^\d+$' -or [int]$oldMax -le 0) { $oldMax = '42' }
    Info ('    rollback: net accounts /maxpwage:' + $oldMax)
    $rb = @(net accounts /maxpwage:$oldMax 2>&1 | ForEach-Object { [string]$_ })
    Info ('    rollback exitCode=' + $LASTEXITCODE)
    foreach ($o in $rb) { $t = Flat $o 200; if ($t -ne '') { Info ('      rb: ' + $t) } }
    $stRb = Get-AcctState 'ROLLEDBACK'
    if ($stRb.pexpired -eq '0') {
        Note ('ROLLBACK-OK: PasswordExpired is back to 0 after /maxpwage:' + $oldMax + '. minpwlen and uniquepw are still hardened; only the never-expire part was withdrawn. Needs a human decision before retrying it.')
    } else {
        Note ('ROLLBACK-INEFFECTIVE: PasswordExpired still ' + $stRb.pexpired + ' after restoring maxpwage => the cause is NOT this script. Verify by console VNC before doing anything else.')
    }
}

# ------------------------------------------------------------------ cleanup of throwaways
foreach ($p in @($InfPath, $DbPath, $LogPath, $SnapBefore, $SnapAfter)) {
    Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue
    Info ('    cleanup ' + [IO.Path]::GetFileName($p) + ' removed=' + (-not (Test-Path -LiteralPath $p)))
}

# ------------------------------------------------------------------ 3952 evidence, read-only
Step '[extra] read-only evidence about the rejected `net accounts` attempt'
foreach ($id in @(3952)) {
    $hm = @(net helpmsg $id 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ('    net helpmsg ' + $id + ' lines=' + $hm.Count)
    for ($i = 0; $i -lt $hm.Count; $i++) { Info ('      MSG[' + $i + '] ' + $hm[$i].Trim()) }
}
$ha = @(net help accounts 2>&1 | ForEach-Object { [string]$_ })
Info ('    net help accounts lines=' + $ha.Count)
$capH = [Math]::Min($ha.Count, 90)
for ($i = 0; $i -lt $capH; $i++) {
    $t = Flat $ha[$i] 200
    if ($t -ne '') { Info ('      HELP[' + $i + '] ' + $t) }
}
if ($ha.Count -gt $capH) { Info ('      HELP ... ' + ($ha.Count - $capH) + ' more lines suppressed') }

Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'PWPOLB28147-DONE'