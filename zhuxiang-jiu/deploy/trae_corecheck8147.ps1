# READ-ONLY diagnostic CORECHK8147 for 8.147.66.237 (zyjiu.com).
# Sentinel: CORECHK8147-DONE
#
# WHY. The user reports this box has NO desktop, which voids the secpol.msc guidance and
# may also explain the unexplained result from PWPOLB28147 (InvokeId t-wl072sqm6e1ho8w):
# `secedit /configure` returned exit 0 and logged "task completed successfully" at 63/63,
# yet all nine policy keys in the independent AFTER snapshot were byte-identical to BEFORE.
# Three candidate causes were listed and none was proven. This probe gathers evidence for
# all three plus the OS-edition question, and changes nothing.
#
# THIS SCRIPT WRITES NOTHING PERSISTENT. The only files created are two throwaway
# secedit /export snapshots under $env:TEMP, deleted before the script exits. No registry
# value, account, service, task, firewall rule or policy setting is modified.
#
# Fail-closed (security hard rules 2.3): any query that throws is reported as UNKNOWN,
# never as 0 or PASS. PURE ASCII only: a CJK literal in a file PS 5.1 decodes as GBK
# arrives as mojibake and silently stops matching (false negative, no error).

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'

$Acct = 'Administrator'
$Now = Get-Date
$Cut = [datetime]'2026-11-11 21:00:00'
$Findings = New-Object System.Collections.ArrayList
$script:EvReal = $false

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
    if ($t -match '(?i)(secret|passwd|token|api_key|apikey|access_key|authorization)') {
        return ('<REDACTED len=' + ([string]$s).Length + ' fp=' + (Get-Sha16 $s) + '>')
    }
    return $t
}
function EvTry([hashtable]$filter, [string]$label) {
    $script:EvReal = $false
    try {
        $r = @(Get-WinEvent -FilterHashtable $filter -ErrorAction Stop | Where-Object { $_ })
        $script:EvReal = $true
        return $r
    } catch {
        $msg = Flat ([string]$_.Exception.Message) 160
        if ($msg -match '(?i)(No events were found that match|^\S*\s*$)') { $script:EvReal = $true; return @() }
        Info ('    QUERY-FAILED [' + $label + '] :: ' + $msg + '  => UNKNOWN, not 0')
        return @()
    }
}
function Cnt([int]$n, [string]$label) {
    if (-not $script:EvReal) { return ($label + '=UNKNOWN') }
    return ($label + '=' + $n)
}
function Read-TextAuto([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return @() }
    try { $b = [IO.File]::ReadAllBytes($path) } catch { return @() }
    if ($b.Length -eq 0) { return @() }
    if ($b.Length -ge 2 -and $b[0] -eq 0xFF -and $b[1] -eq 0xFE) {
        return @(([Text.Encoding]::Unicode.GetString($b, 2, $b.Length - 2) -split "`r?`n") | ForEach-Object { [string]$_ })
    }
    return @(([Text.Encoding]::Default.GetString($b) -split "`r?`n") | ForEach-Object { [string]$_ })
}

$stamp = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$SnapNow = Join-Path ([string]$env:TEMP) ('corechk-snap-' + $stamp + '.inf')

Write-Host ('probe=CORECHK8147 target=' + $Acct + ' mode=READ-ONLY-WRITES-NOTHING-PERSISTENT')
Write-Host ('now=' + (FmtDate $Now) + ' cut=' + (FmtDate $Cut))

# ------------------------------------------------ 1 OS edition / is there a GUI
Step '[1/4] OS edition: does a desktop shell exist at all?'
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    Info ('Caption=' + $os.Caption + ' Version=' + $os.Version + ' Build=' + $os.BuildNumber + ' Arch=' + $os.OSArchitecture)
    Info ('InstallationType=' + $os.InstallationType + ' LastBootUpTime=' + (FmtDate $os.LastBootUpTime))
    if ([string]$os.InstallationType -eq 'Server Core') {
        Note ('OS-CORE: InstallationType is literally "Server Core" => no secpol.msc, no gpedit.msc, no mmc GUI. The GUI path is impossible on this box and command line is the only path.')
    } elseif ([string]$os.InstallationType -eq 'Server') {
        Note ('OS-FULL-GUI-CLAIMED: InstallationType is "Server" (full GUI image). If the user still sees no desktop, the shell may be broken or the session may not be the console session.')
    } else {
        Note ('OS-INSTALLTYPE-OTHER: InstallationType=' + $os.InstallationType + ' => edition UNKNOWN, treat as possibly Core')
    }
} catch { Note ('Win32_OperatingSystem FAILED :: ' + (Flat ([string]$_.Exception.Message) 140) + ' => edition UNKNOWN') }

foreach ($vn in @('InstallationType', 'ServerCore', 'EditionID', 'ProductName', 'CurrentBuild', 'DisplayVersion')) {
    try {
        $v = (Get-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -Name $vn -ErrorAction Stop).$vn
        Info ('  reg ' + $vn + ' = ' + $v)
        if ($vn -eq 'ServerCore') {
            if ([string]$v -eq '1') { Note ('REG-SERVERCORE-1: HKLM ServerCore=1 => Server Core confirmed by the registry the setup itself wrote') }
            else { Note ('REG-SERVERCORE-' + $v + ': HKLM ServerCore is not 1 => full GUI image (shell may still be broken)') }
        }
    } catch { Info ('  reg ' + $vn + ' = <absent>') }
}

foreach ($f in @('secpol.msc', 'mmc.exe', 'gpedit.msc', 'explorer.exe', 'secedit.exe', 'net.exe', 'auditpol.exe', 'gpresult.exe')) {
    $p = Join-Path ([string]$env:SystemRoot) ('System32\' + $f)
    $ex = Test-Path -LiteralPath $p
    Info ('  exe ' + $f + ' present=' + $ex)
    if ($f -eq 'secpol.msc') {
        if ($ex) { Note ('SECPOL-PRESENT: secpol.msc exists on disk. If the user still sees no desktop, the problem is the session or the shell, not a missing snap-in.') }
        else { Note ('SECPOL-ABSENT: secpol.msc is NOT on disk => GUI password-policy editing is impossible here. Stop giving GUI instructions for this box.') }
    }
}

try {
    $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
    Info ('PartOfDomain=' + $cs.PartOfDomain + ' Domain=' + $cs.Domain + ' Model=' + $cs.Manufacturer + '/' + $cs.Model)
    if ([string]$cs.PartOfDomain -eq 'True') {
        Note ('DOMAIN-JOINED: this box is domain-joined => domain GPO wins over local policy and local writes get reverted. That alone would explain the secedit no-op.')
    } else {
        Note ('WORKGROUP: not domain-joined => only a LOCAL Registry.pol or a third-party agent could revert a local policy write')
    }
} catch { Note ('Win32_ComputerSystem FAILED :: ' + (Flat ([string]$_.Exception.Message) 120)) }

try {
    Import-Module ServerManager -ErrorAction Stop
    foreach ($fn in @('Server-Gui-Shell', 'Server-Gui-Mgmt-Infra', 'Server-Core')) {
        try {
            $w = Get-WindowsFeature -Name $fn -ErrorAction Stop
            Info ('  feature ' + $fn + ' Installed=' + $w.Installed + ' InstallState=' + $w.InstallState)
        } catch { Info ('  feature ' + $fn + ' = <unqueryable>') }
    }
} catch { Note ('ServerManager module unavailable :: ' + (Flat ([string]$_.Exception.Message) 100) + ' => feature-level GUI state UNKNOWN (older builds / Nano lack it)') }

# ------------------------------------------------ 2 group policy layer
Step '[2/4] Group policy layer: is a Registry.pol owning these settings?'
foreach ($rp in @('C:\Windows\System32\GroupPolicy\Machine\Registry.pol', 'C:\Windows\System32\GroupPolicy\User\Registry.pol')) {
    if (-not (Test-Path -LiteralPath $rp)) { Info ('  ' + $rp + ' = ABSENT'); continue }
    try {
        $it = Get-Item -LiteralPath $rp -ErrorAction Stop
        Info ('  ' + $rp + ' bytes=' + $it.Length + ' mtime=' + (FmtDate $it.LastWriteTime))
        $b = [IO.File]::ReadAllBytes($rp)
        $asUni = [Text.Encoding]::Unicode.GetString($b)
        $hit = @()
        foreach ($k in $Keys) { if ($asUni.IndexOf($k) -ge 0) { $hit += $k } }
        Info ('    utf16 hits among the 9 policy names: ' + ($hit.Count) + ' -> ' + ($hit -join ','))
        if ($hit.Count -gt 0) {
            Note ('REGISTRYPOL-OWNS-PASSWORD-POLICY: ' + $rp + ' literally contains ' + ($hit -join ',') + '. secedit /configure writes LSA then calls RefreshPolicyEx; the GP client re-applies Registry.pol and reverts the write. THIS IS THE ROOT CAUSE of the silent no-op, and it also means any local write (GUI included) will be reverted until Registry.pol is dealt with.')
        } else {
            Note ('REGISTRYPOL-EXISTS-BUT-NO-POLICY-NAMES: ' + $rp + ' exists (' + $it.Length + ' bytes) yet contains none of the nine names => it is NOT the reverter; candidate cause 1 is ruled out for this file')
        }
        $san = -join ($asUni.ToCharArray() | ForEach-Object { if ([int]$_ -ge 32 -and [int]$_ -le 126) { $_ } else { '.' } })
        Info ('    raw utf16 view first 900 chars: ' + $san.Substring(0, [math]::Min(900, $san.Length)))
    } catch { Note ('Registry.pol read FAILED for ' + $rp + ' :: ' + (Flat ([string]$_.Exception.Message) 120) + ' => UNKNOWN, not "no policy"') }
}

try {
    $gr = @(gpresult.exe /scope computer /r 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
    Info ('  gpresult /scope computer /r lines=' + $gr.Count)
    for ($i = 0; $i -lt [math]::Min(45, $gr.Count); $i++) { Info ('    GR[' + $i + '] ' + (SafeStr (Flat $gr[$i] 150))) }
} catch { Info ('  gpresult FAILED :: ' + (Flat ([string]$_.Exception.Message) 120)) }

# ------------------------------------------------ 3 third-party agents
Step '[3/4] Third-party security agents that could re-baseline the box'
$pat = '(?i)(AliYunDun|Aegis|YDService|YDLive|argusagent|CloudMonitor|aliyun-service|AliyunService|assist_service)'
try {
    $ps = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -match $pat -or $_.ExecutablePath -match $pat })
    Info ('  matching processes=' + $ps.Count)
    foreach ($p in $ps) { Info ('    PID=' + $p.ProcessId + ' ' + $p.Name + ' ' + (Flat ([string]$p.ExecutablePath) 120)) }
} catch { Note ('Win32_Process enumeration FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + ' => agent presence UNKNOWN') }
try {
    $sv = @(Get-CimInstance Win32_Service -ErrorAction Stop | Where-Object { $_.Name -match $pat -or $_.PathName -match $pat })
    Info ('  matching services=' + $sv.Count)
    foreach ($s in $sv) { Info ('    SVC ' + $s.Name + ' State=' + $s.State + ' Start=' + $s.StartMode + ' ' + (Flat ([string]$s.PathName) 120)) }
    if ($sv.Count -gt 0) { Note ('AGENT-PRESENT: a cloud security agent is installed and running. Aliyun Security Center can enforce a baseline and silently revert account policy; this is candidate cause 3 and it stays live until ruled out by the 4719 timeline.') }
    else { Note ('AGENT-NOT-MATCHED: no process or service matched the agent name pattern. Does NOT prove absence -- the pattern may simply not cover the installed name.') }
} catch { Note ('Win32_Service enumeration FAILED :: ' + (Flat ([string]$_.Exception.Message) 120) + ' => agent presence UNKNOWN') }
foreach ($d in @('C:\Program Files (x86)\Alibaba\Aegis', 'C:\Program Files\Alibaba\Aegis', 'C:\ProgramData\aliyun')) {
    Info ('  dir ' + $d + ' exists=' + (Test-Path -LiteralPath $d))
}

# ------------------------------------------------ 4 audit trail + live values
Step '[4/4] Policy-change audit trail since 21:00 and the live values right now'
foreach ($eid in @(4719, 4739, 4738, 4724, 4625)) {
    $ev = EvTry @{ LogName = 'Security'; Id = $eid; StartTime = $Cut } ('Security ' + $eid)
    Write-Host ('    ' + (Cnt @($ev).Count ('Security ' + $eid + ' sinceCut')))
    $n = 0
    foreach ($e in $ev) {
        $n++
        if ($n -gt 8) { Info ('      (more suppressed)'); break }
        Info ('      ' + (FmtDate $e.TimeCreated) + ' rec=' + $e.RecordId + ' id=' + $e.Id)
    }
    if ($eid -eq 4719) {
        if ($script:EvReal -and @($ev).Count -eq 0) {
            Note ('NO-4719: zero audit-policy-change events since 21:00 even though secedit /configure claimed success at 22:18. Consistent with the write never reaching LSA at all.')
        } elseif ($script:EvReal) {
            Note ('HAS-4719: ' + @($ev).Count + ' audit-policy-change events exist, so the LSA notification path works. Compare their timestamps against 22:18:19 to see whether secedit reached LSA and was then reverted, or never arrived.')
        }
    }
}

$out = & secedit.exe /export /cfg $SnapNow /areas SECURITYPOLICY 2>&1
if (-not (Test-Path -LiteralPath $SnapNow)) {
    Note ('SECEXPORT-FAILED: secedit /export produced no file :: ' + (Flat ([string]($out -join ' ')) 160) + ' => live policy values UNKNOWN, never PASS')
} else {
    $kv = @{}
    foreach ($line in @(Read-TextAuto $SnapNow)) {
        $mm = [regex]::Match([string]$line, '^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$')
        if ($mm.Success) { $kv[$mm.Groups[1].Value] = $mm.Groups[2].Value }
    }
    Info ('  secedit snapshot parsedKeys=' + $kv.Count)
    foreach ($k in $Keys) {
        $v = '<absent>'
        if ($kv.Contains($k)) { $v = [string]$kv[$k] }
        Info ('    LIVE.' + $k + ' = ' + $v)
    }
    if ($kv.Contains('MinimumPasswordLength') -and [string]$kv['MinimumPasswordLength'] -eq '0') {
        Note ('STILL-UNHARDENED: MinimumPasswordLength is still 0 and the three target values never landed. Nothing to roll back; the box is exactly where Step A left it.')
    }
}

$na = @(net accounts 2>&1 | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne '' })
Info ('  net accounts lines=' + $na.Count)
for ($i = 0; $i -lt $na.Count; $i++) { Info ('    NA[' + $i + '] ' + $na[$i].Trim()) }

foreach ($p in @($SnapNow)) {
    try {
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction Stop; Info ('  cleanup ' + $p + ' removed=True') }
    } catch { Info ('  cleanup ' + $p + ' FAILED :: ' + (Flat ([string]$_.Exception.Message) 100)) }
}

Step 'FINDINGS'
foreach ($f in $Findings) { Write-Host ('    * ' + $f) }
Write-Host ('findingsCount=' + $Findings.Count)
Write-Host 'CORECHK8147-DONE'
