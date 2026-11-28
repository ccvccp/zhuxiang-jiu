# STEP B (PWPOLB8147) -- local password policy hardening on 8.147.66.237 (zyjiu.com).
#
# AUTHORIZATION: the user answered "execute Step B" to an explicit single-item go/no-go
# question, asked only after Step A (POSTBOOT8147, InvokeId t-wl072smfsibjqww) came back
# green. The exact command was shown to the user verbatim before the answer:
#     net accounts /minpwlen:14 /uniquepw:5 /maxpwage:0
# The user had earlier chosen "change to never expires /maxpwage:0" for the 42-day maximum,
# because that 42 days is what expired the password on 2026-11-04 and locked the user's own
# RDP out (NLA cannot complete a logon with an expired password). The fresh password read
# PasswordExpires=2026-12-23 21:08:48 in Step A -- 42 days out, i.e. the same trap re-armed.
#
# WHAT THIS SCRIPT WRITES (complete list):
#   * three local password policy values: MinimumPasswordLength 0 -> 14,
#     PasswordHistorySize 0 -> 5, MaximumPasswordAge 42 days -> unlimited.
#   * two throw-away .inf files under $env:TEMP produced by `secedit /export` and deleted
#     again inside the same function. They hold policy numbers only, never secrets.
#
# WHAT IT DOES NOT TOUCH (explicitly unauthorised / out of scope):
#   lockout threshold-duration-window (must read back 10/10/10), minimum password age,
#   "force logoff when hours expire", clear-text password storage, any account (no
#   enable/disable/rename/unlock, no password is set or read here), any service, any
#   firewall rule, any scheduled task, the SSH-22 and ICMP security group rules, the RDP
#   port. `net accounts` writes policy and validates nothing, so it cannot invalidate the
#   24-character password the user set 20 minutes ago; the only real consequence is that
#   the NEXT change must be >=14 chars and not one of the last 5.
#
# WHY secedit AND NOT `net accounts` FOR THE ASSERTIONS: `net accounts` prints localised
# zh-CN labels, and matching them would need CJK literals in this file. A CJK literal in a
# file read by [IO.File]::ReadAllText loses its BOM and is decoded as GBK by PS 5.1, which
# arrives as mojibake that silently stops matching = false negative with no error. secedit
# exports ENGLISH INI keys (MinimumPasswordLength, PasswordHistorySize, ...) so every
# assertion below is language-independent. The zh-CN `net accounts` table is still printed
# raw and indexed, unmodified, as the human-readable record; its labels are read locally.
#
# FAIL-SAFE: if adsi PasswordExpired flips to 1 after the change (i.e. MaximumPasswordAge=0
# somehow made the brand-new password look expired, which would re-block NLA exactly like
# 2026-11-04), the script immediately restores /maxpwage:<before-value> and says so.
# FAIL-CLOSED (hard rule 2.3): a snapshot that cannot be read yields UNKNOWN, never a PASS.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct = 'Administrator'
$Now  = Get-Date
$Findings = New-Object System.Collections.ArrayList

# Step A (POSTBOOT8147, 21:31:33 target time) measured these; they must be identical after
# the policy write, which is how we prove the policy change did not disturb the credential.
$StepA_PLS  = '2026-11-11 21:08:48'
$StepA_PEXP = '2026-12-23 21:08:48'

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
    $m = $m -replace "`r`n", ' '
    $m = $m -replace "`n", ' '
    $m = $m -replace "`r", ' '
    $m = $m -replace '\s+', ' '
    if ($m.Length -gt $max) { $m = $m.Substring(0, $max) + '...' }
    return $m.Trim()
}
function KeyVal([hashtable]$h, [string]$k) {
    if ($null -eq $h) { return '<nosnap>' }
    if ($h.ContainsKey($k)) { return ([string]$h[$k]) }
    return '<absent>'
}
# secedit /export writes an .inf whose keys are English; parse it, print it, delete it.
function Get-PolSnap([string]$tag) {
    $snap = @{ ok = $false; keys = @{}; n = 0 }
    $tmp = Join-Path ([string]$env:TEMP) ('pwpol-' + $tag + '-' + ([Guid]::NewGuid().ToString('N').Substring(0, 8)) + '.inf')
    try {
        $out = & secedit.exe /export /cfg $tmp /areas SECURITYPOLICY 2>&1
        if (-not (Test-Path -LiteralPath $tmp)) {
            Info ('secedit export produced no file [' + $tag + '] :: ' + (Flat ([string]($out -join ' ')) 140) + '  => policy assertions will be UNKNOWN')
            return $snap
        }
        $snap.ok = $true
        foreach ($line in @(Get-Content -LiteralPath $tmp)) {
            $mm = [regex]::Match([string]$line, '^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$')
            if ($mm.Success) { $snap.keys[$mm.Groups[1].Value] = $mm.Groups[2].Value }
        }
        $snap.n = $snap.keys.Count
        Info ('secedit snapshot [' + $tag + '] parsedKeys=' + $snap.n + ' tmp=' + $tmp)
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        Info ('    tmpRemoved=' + (-not (Test-Path -LiteralPath $tmp)))
        if ($snap.n -eq 0) { $snap.ok = $false; Info ('    zero keys parsed => treating snapshot as UNUSABLE (fail-closed)') }
    } catch {
        Info ('secedit EXCEPTION [' + $tag + '] :: ' + (Flat ([string]$_.Exception.Message) 140))
    }
    return $snap
}
function Show-Snap([string]$tag, $snap) {
    foreach ($k in $Keys) { Info ('  ' + $tag + '.' + $k + ' = ' + (KeyVal $snap.keys $k)) }
}
# raw zh-CN `net accounts`, printed unmodified with an index so the labels can be read locally
function Show-NetAccounts([string]$tag) {
    $ls = @(net accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ($tag + ' net accounts lines=' + $ls.Count)
    for ($i = 0; $i -lt $ls.Count; $i++) { Info ('  ' + $tag + '[' + $i + '] ' + $ls[$i].Trim()) }
    return $ls
}
function Get-AcctState([string]$tag) {
    $st = @{ pls = '<unreadable>'; pexp = '<unreadable>'; enabled = '<unreadable>'; pexpired = '<unreadable>' }
    try {
        $u = Get-LocalUser -Name $Acct -ErrorAction Stop
        $st.pls = FmtDate $u.PasswordLastSet
        $st.pexp = FmtDate $u.PasswordExpires
        $st.enabled = [string]$u.Enabled
    } catch { Info ('Get-LocalUser FAILED [' + $tag + '] :: ' + (Flat ([string]$_.Exception.Message) 120)) }
    try { $st.pexpired = [string]([ADSI]('WinNT://./' + $Acct)).Get('PasswordExpired') } catch { Info ('adsi PasswordExpired FAILED [' + $tag + '] :: ' + (Flat ([string]$_.Exception.Message) 100)) }
    Info ($tag + ' ' + $Acct + ': Enabled=' + $st.enabled + ' PasswordLastSet=' + $st.pls + ' PasswordExpires=' + $st.pexp + ' adsiPasswordExpired=' + $st.pexpired)
    return $st
}

Write-Host ('probe=PWPOLB8147 step=B mode=WRITES-PASSWORD-POLICY-ONLY target=' + $Acct)
Write-Host ('now=' + (FmtDate $Now))
Write-Host 'intendedChange=MinimumPasswordLength 0->14, PasswordHistorySize 0->5, MaximumPasswordAge 42d->unlimited'

# ------------------------------------------------------------------ 1
Step '[1/5] BEFORE snapshot'
$before = Get-PolSnap 'before'
Show-Snap 'BEFORE' $before
[void](Show-NetAccounts 'BEFORE')
$stBefore = Get-AcctState 'BEFORE'

# ------------------------------------------------------------------ 2
Step '[2/5] APPLY  net accounts /minpwlen:14 /uniquepw:5 /maxpwage:0'
$applied = $false
try {
    $ap = @(net accounts /minpwlen:14 /uniquepw:5 /maxpwage:0 2>&1 | ForEach-Object { [string]$_ })
    $ec = $LASTEXITCODE
    Info ('exitCode=' + $ec + ' outLines=' + $ap.Count)
    foreach ($l in $ap) { Info ('  out: ' + (Flat $l 150)) }
    if ($ec -eq 0) { $applied = $true; Note ('APPLY-OK: net accounts returned exit code 0') }
    else { Note ('APPLY-FAILED: net accounts returned exit code ' + $ec + ' => policy may be unchanged or partially changed; the AFTER snapshot below decides') }
} catch { Note ('APPLY-EXCEPTION :: ' + (Flat ([string]$_.Exception.Message) 140)) }

# ------------------------------------------------------------------ 3
Step '[3/5] AFTER snapshot'
$after = Get-PolSnap 'after'
Show-Snap 'AFTER' $after
[void](Show-NetAccounts 'AFTER')
$stAfter = Get-AcctState 'AFTER'

# ------------------------------------------------------------------ 4
Step '[4/5] assertions'
if (-not $before.ok -or -not $after.ok) {
    Note ('VERDICT-B UNKNOWN: secedit snapshots unusable (before.ok=' + $before.ok + ' after.ok=' + $after.ok + ') => no machine assertion made. Read the indexed BEFORE/AFTER net accounts lines above by hand; nothing is claimed to be green.')
} else {
    foreach ($t in @(
        @{ k = 'MinimumPasswordLength'; want = '14';  lbl = 'B1-minpwlen' },
        @{ k = 'PasswordHistorySize';   want = '5';   lbl = 'B2-uniquepw' },
        @{ k = 'MaximumPasswordAge';    want = '-1';  lbl = 'B3-maxpwage-unlimited' })) {
        $bv = KeyVal $before.keys $t.k
        $av = KeyVal $after.keys $t.k
        Info ($t.lbl + ': ' + $t.k + ' ' + $bv + ' -> ' + $av + ' (want ' + $t.want + ')')
        if ($av -ceq $t.want) { Note ('ASSERT ' + $t.lbl + ' PASS: ' + $t.k + '=' + $av) }
        elseif ($t.k -eq 'MaximumPasswordAge' -and ($av -eq '<absent>' -or $av -eq '0')) {
            Note ('ASSERT ' + $t.lbl + ' PASS-equivalent: ' + $t.k + '=' + $av + ' (this build expresses "unlimited" as ' + $av + ' rather than -1); confirm against the AFTER net accounts line showing no day count')
        } else { Note ('ASSERT ' + $t.lbl + ' FAIL: ' + $t.k + '=' + $av + ' expected ' + $t.want) }
    }
    foreach ($t in @(
        @{ k = 'LockoutBadCount';           lbl = 'B4-lockoutThreshold' },
        @{ k = 'LockoutDuration';           lbl = 'B5-lockoutDuration' },
        @{ k = 'ResetLockoutCount';         lbl = 'B6-lockoutWindow' },
        @{ k = 'MinimumPasswordAge';        lbl = 'B7-minpwage' },
        @{ k = 'ForceLogoffWhenHourExpire'; lbl = 'B8-forceLogoff' },
        @{ k = 'ClearTextPassword';         lbl = 'B9-clearText' })) {
        $bv = KeyVal $before.keys $t.k
        $av = KeyVal $after.keys $t.k
        if ($av -ceq $bv) { Note ('ASSERT ' + $t.lbl + ' PASS-untouched: ' + $t.k + ' still ' + $av) }
        else { Note ('ASSERT ' + $t.lbl + ' FAIL: ' + $t.k + ' moved ' + $bv + ' -> ' + $av + ' -- this value was NOT in scope') }
    }
    if ((KeyVal $after.keys 'LockoutBadCount') -eq '10' -and (KeyVal $after.keys 'LockoutDuration') -eq '10' -and (KeyVal $after.keys 'ResetLockoutCount') -eq '10') {
        Note 'ASSERT B456-literal PASS: lockout policy reads 10 / 10 / 10 exactly as before'
    } else {
        Note ('ASSERT B456-literal CHECK: lockout policy reads ' + (KeyVal $after.keys 'LockoutBadCount') + ' / ' + (KeyVal $after.keys 'LockoutDuration') + ' / ' + (KeyVal $after.keys 'ResetLockoutCount') + ' (10 / 10 / 10 expected)')
    }
}

# ------------------------------------------------------------------ 5
Step '[5/5] collateral check on the credential + fail-safe'
if ($stAfter.pls -ceq $stBefore.pls -and $stBefore.pls -ceq $StepA_PLS) {
    Note ('VERDICT-B-pwd PASS: PasswordLastSet is still ' + $stAfter.pls + ' => the policy write did not touch the password itself')
} else {
    Note ('VERDICT-B-pwd CHECK: PasswordLastSet reads ' + $stAfter.pls + ' (BEFORE ' + $stBefore.pls + ', Step A ' + $StepA_PLS + ')')
}
if ($stAfter.enabled -ceq 'True') { Note 'VERDICT-B-enabled PASS: account still Enabled=True' }
else { Note ('VERDICT-B-enabled FAIL: Enabled=' + $stAfter.enabled) }

if ($stAfter.pexpired -eq '0') {
    Note ('VERDICT-B-nla PASS: adsi PasswordExpired is still 0, so NLA can complete a logon. PasswordExpires now reads ' + $stAfter.pexp + ' (was ' + $stBefore.pexp + '); with MaximumPasswordAge=unlimited a null or non-future value here means "never", not "expired" -- PasswordExpired=0 is the authoritative bit.')
} elseif ($stAfter.pexpired -eq '<unreadable>') {
    Note 'VERDICT-B-nla UNKNOWN: adsi PasswordExpired could not be read after the change => not claiming green'
} else {
    Note ('VERDICT-B-nla FAIL: adsi PasswordExpired=' + $stAfter.pexpired + ' after the policy write => rolling MaximumPasswordAge back')
    $oldMax = KeyVal $before.keys 'MaximumPasswordAge'
    if ($oldMax -notmatch '^\d+$' -or [int]$oldMax -le 0) { $oldMax = '42' }
    $rb = @(net accounts /maxpwage:$oldMax 2>&1 | ForEach-Object { [string]$_ })
    Info ('rollback exitCode=' + $LASTEXITCODE + ' maxpwage=' + $oldMax)
    foreach ($l in $rb) { Info ('  rb: ' + (Flat $l 150)) }
    $stRb = Get-AcctState 'ROLLEDBACK'
    if ($stRb.pexpired -eq '0') { Note ('ROLLBACK-OK: /maxpwage:' + $oldMax + ' restored PasswordExpired=0. minpwlen and uniquepw are still hardened; only the never-expire part was withdrawn. Needs a human decision before retrying.') }
    else { Note ('ROLLBACK-INEFFECTIVE: PasswordExpired is still ' + $stRb.pexpired + ' after restoring /maxpwage:' + $oldMax + ' => the cause is NOT this script. Verify by console VNC before doing anything else.') }
}

Write-Host ''
Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'PWPOLB8147-DONE'
