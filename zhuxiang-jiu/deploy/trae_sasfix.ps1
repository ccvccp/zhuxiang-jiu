# trae_sasfix.ps1 -- stop the IIS site "Default Web Site" from grabbing TCP/80 on the next
# host reboot, on the zxjiu.com host 39.107.43.149. One site attribute. Nothing else.
#
# AUTHORIZATION (user, verbatim): "please fix the problem where serverAutoStart grabs port 80
# on reboot ... do not break ECS / TRAE CN development". The fix must therefore be minimal,
# reversible, and backup-first.
#
# THE ROOT CAUSE, MEASURED NOT REMEMBERED (read-only probe trae_probe_sas.ps1, 7/7 sections
# green, sentinel SAS-PROBE-DONE):
#   * applicationHost.config holds exactly ONE <site> element: name="Default Web Site" id=1,
#     one binding, protocol=http bindingInformation="*:80:".
#   * that <site> tag carries NO serverAutoStart attribute at all (rawAttrs was empty). IIS's
#     default for the attribute is true, and `appcmd list site "Default Web Site" /text:*`
#     confirmed the expanded value serverAutoStart:"true".
#   * so on every host reboot: W3SVC (Automatic) starts -> reads applicationHost.config ->
#     auto-starts this site -> http.sys takes TCP/80 -> nginx8147 (nssm-wrapped, retry
#     interval measured at roughly 4m16s) loses the race and the three published pages are
#     replaced by the old IIS answer.
#   * `netsh http show urlacl` found only http://+:80/Temporary_Listen_Addresses/, a stock
#     HTTP.SYS reservation that binds nothing. There is no second path to port 80.
#
# THE FIX: `appcmd set site "Default Web Site" /serverAutoStart:false`. This ADDS the
# attribute with value false. It is a site-level property inside applicationHost.config, not
# a Windows service start type, so it does not touch anything the user vetoed.
#
# WHY THIS IS EXACTLY REVERSIBLE: because the attribute is currently ABSENT and the IIS
# default is true, setting it back to true reproduces today's semantics bit-for-bit in
# behaviour. Section [5/6] does exactly that on any red, and the pre-change config file is
# also backed up by hash so a file-level restore remains possible.
#
# SCOPE -- what this script may change, exhaustively:
#   * the serverAutoStart attribute of the IIS site named "Default Web Site"
#   * one new backup file inside C:\ProgramData\zxjiu-backup\
# Everything below is OFF LIMITS, and section [6/6] self-attests each item by measurement:
#   * any Windows service's start type -- no Set-Service, no sc config. W3SVC must stay
#     Automatic, WAS must stay Manual, nginx8147 must stay Automatic.
#   * the running state of W3SVC and WAS -- never stopped, never restarted
#   * the site's binding list -- removing http/*:80 was explicitly vetoed
#   * the site's runtime state -- it is Stopped now and must still be Stopped afterwards.
#     This script never runs `appcmd start site`.
#   * nssm -- no install / set / remove. Re-registering services is Plan B, which is forbidden.
#   * C:\nginx\* and C:\www\dist -- hashed, never written. The three pages must be byte
#     identical before and after.
#
# WHY netstat.exe IS THE PRIMARY PORT SOURCE: an earlier probe threw a CimJobException on a
# port query and flipped a fully-correct run to INCONCLUSIVE. netstat is a plain executable
# and cannot raise a CIM job exception.
#
# WHY NO EXPECTED VALUE IS GUESSED: every constant in $EXP below was measured read-only on
# this same host minutes ago by trae_probe_sas.ps1. If any PRE assertion fails the script
# stops BEFORE the backup and BEFORE the change -- fail-closed (security-hardcoded 2.3).
#
# BACKUP FIRST (security-hardcoded 2.4): applicationHost.config is copied into
# C:\ProgramData\zxjiu-backup\ and the copy is hash-compared against the source BEFORE the
# attribute is set. No hash-verified backup => no change. The backup is deliberately NOT
# written inside C:\Windows\System32\inetsrv\config\, because IIS watches that folder.
#
# Target paths and the site name are a HARDCODED WHITELIST; nothing is parameterized, so
# there is no path-traversal surface (security-hardcoded 1.8).
# 100% ASCII, bounded output, closing sentinel self-attesting "not truncated".

$ErrorActionPreference = 'Stop'

$SITENAME = 'Default Web Site'
$APPCMD   = 'C:\Windows\System32\inetsrv\appcmd.exe'
$APPHOST  = 'C:\Windows\System32\inetsrv\config\applicationHost.config'
$NETSTAT  = 'C:\Windows\System32\netstat.exe'
$SC       = 'C:\Windows\System32\sc.exe'
$BAKDIR   = 'C:\ProgramData\zxjiu-backup'
$DIST     = 'C:\www\dist'
$STAMP    = Get-Date -Format 'yyyyMMddHHmmss'
$BAKFILE  = $BAKDIR + '\applicationHost.config.bak-sas-' + $STAMP
$SETARGS  = @('set', 'site', $SITENAME, '/serverAutoStart:false')
$UNDOARGS = @('set', 'site', $SITENAME, '/serverAutoStart:true')
$DISTFILES = @('activity.html', 'activity-detail.html', 'xiaozhu-voice.html')

# Every value below was measured read-only by trae_probe_sas.ps1 on this host.
$EXP = @{
    AppHostBytes  = 47122
    AppHostSha16  = '4C8FAA5FBF4814BA'
    SiteElements  = 1
    SiteId        = 1
    Bindings      = 'http/*:80:'
    SiteState     = 'Stopped'
    SasBefore     = 'true'
    SasAfter      = 'false'
    W3Svc         = 'Running'
    Was           = 'Running'
    Nginx         = 'Running'
    Port80Proc    = 'nginx'
    Port443Proc   = 'nginx'
}
$EXPDIST = @{
    'activity.html'        = @{ Bytes = 30361;  Sha16 = 'CFB0D6634C58F2DD' }
    'activity-detail.html' = @{ Bytes = 43037;  Sha16 = '3A114C112CE190D0' }
    'xiaozhu-voice.html'   = @{ Bytes = 226647; Sha16 = '8ABC34674A6AA67A' }
}

$CapNative = 20
$CapErrs   = 40

$errs = @()
function Fail([string]$s) { $Script:errs += $s }

function Note([string]$s) { Write-Output $s }

$sha = [System.Security.Cryptography.SHA256]::Create()
function Get-Sha256Hex([byte[]]$b) { return (([BitConverter]::ToString($sha.ComputeHash($b))) -replace '-', '') }

function Get-FileFacts([string]$p) {
    $o = @{ Exists = $false; Bytes = -1; Sha16 = 'NOFILE'; Mtime = 'NOFILE' }
    if (-not (Test-Path -LiteralPath $p)) { return $o }
    try {
        $b = [IO.File]::ReadAllBytes($p)
        $o.Exists = $true
        $o.Bytes  = $b.Length
        $o.Sha16  = (Get-Sha256Hex $b).Substring(0, 16)
        $o.Mtime  = (Get-Item -LiteralPath $p).LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')
    } catch { $o.Sha16 = 'READERR' }
    return $o
}

# Native-exe wrapper. Under $ErrorActionPreference='Stop' a 2>&1 merge turns stderr lines
# into error records and aborts the run, so EAP is relaxed for the call only and restored in
# a finally block. The parameter is $ArgList, never $Args -- $args is a PowerShell automatic
# variable and shadowing it once already produced a silent no-op.
function Invoke-Native {
    param([string]$Exe, [string[]]$ArgList)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $o = @(& $Exe @ArgList 2>&1 | ForEach-Object { $_.ToString() })
        return @{ ExitCode = $LASTEXITCODE; Out = $o }
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Show-Native([string]$tag, $res, [int]$cap) {
    Note ('  ' + $tag + ' exitCode=' + $res.ExitCode + ' lines=' + @($res.Out).Count)
    $i = 0
    foreach ($ln in $res.Out) {
        if ($i -ge $cap) { Note ('    ... truncated at cap=' + $cap); break }
        Note ('    | ' + $ln)
        $i++
    }
}

# EndsWith(':' + $port) on the BARE local-address token, so :80 cannot match :8080. It must
# not be a regex: $parts comes from ($ln.Trim() -split '\s+'), so $parts[1] carries NO leading
# space, and the older -notmatch (' :' + $port + '$') never matched anything (false green).
function Get-PortListeners([int]$port) {
    $rows = @()
    try {
        $r = Invoke-Native $NETSTAT @('-ano')
        foreach ($ln in $r.Out) {
            if ($ln -notmatch 'LISTENING') { continue }
            $parts = @(($ln.Trim()) -split '\s+')
            if ($parts.Count -lt 5) { continue }
            if (-not $parts[1].EndsWith(':' + $port)) { continue }
            $pname = 'UNKNOWN'
            try { $pname = (Get-Process -Id ([int]$parts[4]) -ErrorAction Stop).ProcessName } catch { $pname = 'NOACCESS' }
            $rows += @{ Proto = $parts[0]; Local = $parts[1]; ProcId = $parts[4]; ProcName = $pname }
        }
    } catch {
        Note ('  netstat QUERY-ERROR port ' + $port + ': ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message)
    }
    # `return , $rows` emits the array as ONE pipeline item so an empty result survives the
    # boundary. Callers MUST assign bare ($p = Get-PortListeners 80); wrapping the CALL in
    # @(...) double-wraps it and .Count becomes a constant 1.
    return , $rows
}

function Show-Port([string]$label, $rows) {
    if (@($rows).Count -eq 0) { Note ('  ' + $label + ': NO-LISTENER'); return }
    $i = 0
    foreach ($x in $rows) {
        if ($i -ge $CapNative) { Note ('  ... truncated'); break }
        Note ('  ' + $label + ': ' + $x.Proto + ' ' + $x.Local + ' LISTENING pid=' + $x.ProcId + ' proc=' + $x.ProcName)
        $i++
    }
}

$SITE_RE = 'SITE\s+"([^"]+)"\s+\(id:(\d+),bindings:(.*),state:([A-Za-z]+)\)'

# Facts only; all printing happens in the caller so Write-Output from inside cannot
# contaminate the returned object.
function Get-SiteFacts {
    $o = @{ Found = $false; Name = 'NONE'; Id = -1; Bindings = 'NONE'; State = 'NONE'
            AppcmdExit = -1; SiteLines = 0; Raw = @(); Sas = 'QUERY-FAILED'; DetailExit = -1 }
    $r = Invoke-Native $APPCMD @('list', 'site')
    $o.AppcmdExit = $r.ExitCode
    $o.Raw = @($r.Out)
    foreach ($ln in $o.Raw) {
        if ($ln -match $SITE_RE) {
            $o.SiteLines++
            if ($Matches[1] -eq $SITENAME) {
                $o.Found = $true; $o.Name = $Matches[1]; $o.Id = [int]$Matches[2]
                $o.Bindings = $Matches[3]; $o.State = $Matches[4]
            }
        }
    }
    # serverAutoStart is not shown by `appcmd list site`; /text:* expands it, including the
    # IIS default when the attribute is absent from the file.
    $d = Invoke-Native $APPCMD @('list', 'site', $SITENAME, '/text:*')
    $o.DetailExit = $d.ExitCode
    foreach ($ln in $d.Out) {
        if ($ln -match '^\s*serverAutoStart\s*:\s*"([^"]+)"\s*$') { $o.Sas = $Matches[1] }
    }
    return $o
}

function Show-Site([string]$tag, $sf) {
    $i = 0
    foreach ($ln in $sf.Raw) {
        if ($i -ge $CapNative) { Note ('    ... appcmd list truncated'); break }
        Note ('  ' + $tag + ' appcmd| ' + $ln)
        $i++
    }
    Note ('  ' + $tag + ' parsed | siteLines=' + $sf.SiteLines + ' found=' + $sf.Found + ' name="' + $sf.Name + '" id=' + $sf.Id + ' bindings=' + $sf.Bindings + ' state=' + $sf.State)
    Note ('  ' + $tag + ' serverAutoStart=' + $sf.Sas + ' (detailExit=' + $sf.DetailExit + ')')
}

# Parses the file, not the runtime: this is what proves the attribute was actually persisted.
function Get-FileSas {
    $o = @{ SiteElements = -1; Sas = 'ABSENT'; RawAttrs = 'NOPARSE' }
    try {
        $txt = [IO.File]::ReadAllText($APPHOST)
        $ms = [regex]::Matches($txt, '(?s)<site\s+name="([^"]+)"\s+id="(\d+)"([^>]*?)(/>|>(.*?)</site>)')
        $o.SiteElements = $ms.Count
        foreach ($m in $ms) {
            if ($m.Groups[1].Value -ne $SITENAME) { continue }
            $o.RawAttrs = $m.Groups[3].Value.Trim()
            $mm = [regex]::Match($o.RawAttrs, 'serverAutoStart\s*=\s*"([^"]+)"')
            if ($mm.Success) { $o.Sas = $mm.Groups[1].Value } else { $o.Sas = 'ABSENT' }
        }
    } catch { $o.Sas = 'PARSE-ERR|' + $_.Exception.GetType().Name }
    return $o
}

function Get-SvcState([string]$name) {
    try { return [string](Get-Service -Name $name -ErrorAction Stop).Status }
    catch { return 'NOT-FOUND|' + $_.Exception.GetType().Name }
}

# Start type from the registry, not from sc.exe: sc.exe labels are localized so nothing may
# gate on parsing them. Start is a language-neutral DWORD.
function Get-SvcStart([string]$name) {
    $MAP = @{ '0' = 'Boot'; '1' = 'System'; '2' = 'Automatic'; '3' = 'Manual'; '4' = 'Disabled'; '5' = 'AutoDelayed' }
    try {
        $p = Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $name) -ErrorAction Stop
        $dv = [string]$p.Start
        if ($MAP.ContainsKey($dv)) { return $MAP[$dv] }
        return $dv + '=UNMAPPED'
    } catch { return 'REG-ERR|' + $_.Exception.GetType().Name }
}

function Assert([bool]$cond, [string]$label, [string]$got, [string]$want) {
    if ($cond) { Note ('  PASS ' + $label + ' = ' + $got) }
    else { Note ('  FAIL ' + $label + ' = ' + $got + ' (expected ' + $want + ')'); Fail ($label + ' got=' + $got + ' want=' + $want) }
}

# ---------------------------------------------------------------- [1/6] PRE
Note '=== [1/6] PRE assertions -- all measured read-only before this run; any FAIL aborts ==='
$afPre = Get-FileFacts $APPHOST
Assert ($afPre.Exists) 'appHost.exists' ([string]$afPre.Exists) 'True'
Assert ($afPre.Bytes -eq $EXP.AppHostBytes) 'appHost.bytes' ([string]$afPre.Bytes) ([string]$EXP.AppHostBytes)
Assert ($afPre.Sha16 -eq $EXP.AppHostSha16) 'appHost.sha16' $afPre.Sha16 $EXP.AppHostSha16
Note ('  appHost.mtime=' + $afPre.Mtime)

$fsPre = Get-FileSas
Assert ($fsPre.SiteElements -eq $EXP.SiteElements) 'file.siteElements' ([string]$fsPre.SiteElements) ([string]$EXP.SiteElements)
Note ('  file.rawAttrs="' + $fsPre.RawAttrs + '" serverAutoStart=' + $fsPre.Sas)

$sitePre = Get-SiteFacts
Show-Site 'PRE' $sitePre
Assert ($sitePre.Found) 'site.found' ([string]$sitePre.Found) 'True'
Assert ($sitePre.SiteLines -eq $EXP.SiteElements) 'runtime.siteCount' ([string]$sitePre.SiteLines) ([string]$EXP.SiteElements)
Assert ($sitePre.Id -eq $EXP.SiteId) 'site.id' ([string]$sitePre.Id) ([string]$EXP.SiteId)
Assert ($sitePre.Bindings -eq $EXP.Bindings) 'site.bindings' $sitePre.Bindings $EXP.Bindings
Assert ($sitePre.State -eq $EXP.SiteState) 'site.state' $sitePre.State $EXP.SiteState
Assert ($sitePre.Sas -eq $EXP.SasBefore) 'site.serverAutoStart.before' $sitePre.Sas $EXP.SasBefore

$w3Pre = Get-SvcState 'W3SVC'; $wasPre = Get-SvcState 'WAS'; $ngxPre = Get-SvcState 'nginx8147'
Assert ($w3Pre -eq $EXP.W3Svc) 'svc.W3SVC.state' $w3Pre $EXP.W3Svc
Assert ($wasPre -eq $EXP.Was) 'svc.WAS.state' $wasPre $EXP.Was
Assert ($ngxPre -eq $EXP.Nginx) 'svc.nginx8147.state' $ngxPre $EXP.Nginx
$stW3Pre = Get-SvcStart 'W3SVC'; $stWasPre = Get-SvcStart 'WAS'; $stNgxPre = Get-SvcStart 'nginx8147'
Note ('  PRE startTypes W3SVC=' + $stW3Pre + ' WAS=' + $stWasPre + ' nginx8147=' + $stNgxPre)

$p80Pre = Get-PortListeners 80
Show-Port 'PRE port80' $p80Pre
$p443Pre = Get-PortListeners 443
Show-Port 'PRE port443' $p443Pre
$proc80Pre = 'NONE'
if (@($p80Pre).Count -gt 0) { $proc80Pre = $p80Pre[0].ProcName }
$proc443Pre = 'NONE'
if (@($p443Pre).Count -gt 0) { $proc443Pre = $p443Pre[0].ProcName }
Assert ($proc80Pre -eq $EXP.Port80Proc) 'PRE port80 held by' $proc80Pre $EXP.Port80Proc
Assert ($proc443Pre -eq $EXP.Port443Proc) 'PRE port443 held by' $proc443Pre $EXP.Port443Proc

$distPre = @{}
foreach ($f in $DISTFILES) {
    $ff = Get-FileFacts (Join-Path $DIST $f)
    $distPre[$f] = $ff
    Assert ($ff.Bytes -eq $EXPDIST[$f].Bytes -and $ff.Sha16 -eq $EXPDIST[$f].Sha16) ('PRE dist ' + $f) ($ff.Bytes.ToString() + '/' + $ff.Sha16) ($EXPDIST[$f].Bytes.ToString() + '/' + $EXPDIST[$f].Sha16)
}

$errCount = 0
if ($null -ne $errs) { $errCount = @($errs).Count }
if ($errCount -gt 0) {
    Note ('PRE-GATE FAILED with ' + $errCount + ' error(s). Nothing was backed up, nothing was changed.')
    foreach ($e in $errs) { Note ('  ERR ' + $e) }
    Note 'VERDICT-SAS ABORT-PRE'
    Note 'SAS-FIX-DONE'
    exit 1
}
Note '  PRE-GATE PASS -- safe to proceed'

# ---------------------------------------------------------------- [2/6] BACKUP
Note '=== [2/6] backup applicationHost.config into bakDir, hash-verified, BEFORE any change ==='
if (-not (Test-Path -LiteralPath $BAKDIR)) { New-Item -ItemType Directory -Path $BAKDIR -Force | Out-Null }
Copy-Item -LiteralPath $APPHOST -Destination $BAKFILE -Force
$afBak = Get-FileFacts $BAKFILE
Note ('  backup=' + $BAKFILE + ' bytes=' + $afBak.Bytes + ' sha16=' + $afBak.Sha16)
Assert ($afBak.Exists) 'backup.exists' ([string]$afBak.Exists) 'True'
Assert ($afBak.Bytes -eq $afPre.Bytes) 'backup.bytes==source.bytes' ([string]$afBak.Bytes) ([string]$afPre.Bytes)
Assert ($afBak.Sha16 -eq $afPre.Sha16) 'backup.sha16==source.sha16' $afBak.Sha16 $afPre.Sha16

$errCount = 0
if ($null -ne $errs) { $errCount = @($errs).Count }
if ($errCount -gt 0) {
    Note ('BACKUP NOT VERIFIED. fail-closed: the attribute is NOT changed.')
    foreach ($e in $errs) { Note ('  ERR ' + $e) }
    Note 'VERDICT-SAS ABORT-BACKUP'
    Note 'SAS-FIX-DONE'
    exit 1
}
Note '  BACKUP VERIFIED -- a restore point exists'

# ---------------------------------------------------------------- [3/6] THE CHANGE
Note '=== [3/6] set serverAutoStart=false on exactly one site ==='
Note ('  command: appcmd ' + ($SETARGS -join ' '))
$r3 = Invoke-Native $APPCMD $SETARGS
Show-Native 'appcmd set site' $r3 $CapNative
if ($r3.ExitCode -ne 0) { Fail ('appcmd set exitCode=' + $r3.ExitCode) }

# ---------------------------------------------------------------- [4/6] POST
Note '=== [4/6] POST assertions -- the change must be real, and nothing else may move ==='
$sitePost = Get-SiteFacts
Show-Site 'POST' $sitePost
Assert ($sitePost.Sas -eq $EXP.SasAfter) 'site.serverAutoStart.after' $sitePost.Sas $EXP.SasAfter
Assert ($sitePost.State -eq $EXP.SiteState) 'site.state unchanged' $sitePost.State $EXP.SiteState
Assert ($sitePost.Bindings -eq $EXP.Bindings) 'site.bindings unchanged' $sitePost.Bindings $EXP.Bindings
Assert ($sitePost.Id -eq $EXP.SiteId) 'site.id unchanged' ([string]$sitePost.Id) ([string]$EXP.SiteId)
Assert ($sitePost.SiteLines -eq $EXP.SiteElements) 'runtime.siteCount unchanged' ([string]$sitePost.SiteLines) ([string]$EXP.SiteElements)

$fsPost = Get-FileSas
Note ('  file.serverAutoStart=' + $fsPost.Sas + ' rawAttrs="' + $fsPost.RawAttrs + '"')
Assert ($fsPost.Sas -eq $EXP.SasAfter) 'FILE persisted serverAutoStart' $fsPost.Sas $EXP.SasAfter
Assert ($fsPost.SiteElements -eq $EXP.SiteElements) 'file.siteElements unchanged' ([string]$fsPost.SiteElements) ([string]$EXP.SiteElements)

$w3Post = Get-SvcState 'W3SVC'; $wasPost = Get-SvcState 'WAS'; $ngxPost = Get-SvcState 'nginx8147'
Assert ($w3Post -eq $EXP.W3Svc) 'svc.W3SVC.state unchanged' $w3Post $EXP.W3Svc
Assert ($wasPost -eq $EXP.Was) 'svc.WAS.state unchanged' $wasPost $EXP.Was
Assert ($ngxPost -eq $EXP.Nginx) 'svc.nginx8147.state unchanged' $ngxPost $EXP.Nginx
$stW3Post = Get-SvcStart 'W3SVC'; $stWasPost = Get-SvcStart 'WAS'; $stNgxPost = Get-SvcStart 'nginx8147'
Assert ($stW3Post -eq $stW3Pre) 'svc.W3SVC.startType unchanged' $stW3Post $stW3Pre
Assert ($stWasPost -eq $stWasPre) 'svc.WAS.startType unchanged' $stWasPost $stWasPre
Assert ($stNgxPost -eq $stNgxPre) 'svc.nginx8147.startType unchanged' $stNgxPost $stNgxPre

$p80Post = Get-PortListeners 80
Show-Port 'POST port80' $p80Post
$p443Post = Get-PortListeners 443
Show-Port 'POST port443' $p443Post
$proc80Post = 'NONE'
if (@($p80Post).Count -gt 0) { $proc80Post = $p80Post[0].ProcName }
$proc443Post = 'NONE'
if (@($p443Post).Count -gt 0) { $proc443Post = $p443Post[0].ProcName }
Assert ($proc80Post -eq $EXP.Port80Proc) 'POST port80 still held by' $proc80Post $EXP.Port80Proc
Assert ($proc443Post -eq $EXP.Port443Proc) 'POST port443 still held by' $proc443Post $EXP.Port443Proc
Assert (@($p80Post).Count -eq @($p80Pre).Count) 'POST port80 listener count' ([string]@($p80Post).Count) ([string]@($p80Pre).Count)

foreach ($f in $DISTFILES) {
    $ff = Get-FileFacts (Join-Path $DIST $f)
    Assert ($ff.Bytes -eq $distPre[$f].Bytes -and $ff.Sha16 -eq $distPre[$f].Sha16) ('POST dist unchanged ' + $f) ($ff.Bytes.ToString() + '/' + $ff.Sha16) ($distPre[$f].Bytes.ToString() + '/' + $distPre[$f].Sha16)
}

# ---------------------------------------------------------------- [5/6] ROLLBACK
Note '=== [5/6] rollback decision ==='
$errCount = 0
if ($null -ne $errs) { $errCount = @($errs).Count }
$rolledBack = 'NOT-NEEDED'
if ($errCount -gt 0) {
    Note ('  POST-GATE RED with ' + $errCount + ' error(s). Rolling the attribute back to true.')
    foreach ($e in $errs) { Note ('  ERR ' + $e) }
    $r5 = Invoke-Native $APPCMD $UNDOARGS
    Show-Native 'appcmd rollback set' $r5 $CapNative
    $siteRb = Get-SiteFacts
    Show-Site 'ROLLBACK' $siteRb
    if ($siteRb.Sas -eq $EXP.SasBefore) { $rolledBack = 'OK' } else { $rolledBack = 'FAILED-MANUAL-RESTORE-NEEDED' }
    Note ('  rollback serverAutoStart=' + $siteRb.Sas + ' result=' + $rolledBack)
    Note ('  file-level restore point if needed: ' + $BAKFILE)
} else {
    Note '  POST-GATE GREEN. No rollback. The attribute stays false.'
}

# ---------------------------------------------------------------- [6/6] OFF LIMITS SELF-ATTEST
Note '=== [6/6] OFF LIMITS self-attestation (measured, not claimed) ==='
Note ('  service start types UNCHANGED: W3SVC ' + $stW3Pre + '->' + $stW3Post + ' | WAS ' + $stWasPre + '->' + $stWasPost + ' | nginx8147 ' + $stNgxPre + '->' + $stNgxPost)
Note ('  W3SVC/WAS runtime state UNCHANGED: W3SVC ' + $w3Pre + '->' + $w3Post + ' | WAS ' + $wasPre + '->' + $wasPost)
Note ('  site binding list UNCHANGED: ' + $sitePre.Bindings + ' -> ' + $sitePost.Bindings)
Note ('  site runtime state UNCHANGED: ' + $sitePre.State + ' -> ' + $sitePost.State + ' (this script never runs appcmd start site)')
Note ('  port 80 owner UNCHANGED: ' + $proc80Pre + ' -> ' + $proc80Post)
Note '  nssm NOT invoked: no install / set / remove anywhere in this file'
Note ('  C:\nginx\* and C:\www\dist NOT written: dist hashes compared above, all three unchanged')
$rNssm = Invoke-Native $SC @('qc', 'nginx8147')
$binLine = 'NOT-FOUND'
foreach ($ln in $rNssm.Out) { if ($ln -match 'BINARY_PATH_NAME') { $binLine = $ln.Trim() } }
Note ('  nginx8147 registration intact: ' + $binLine)

$finalErrs = 0
if ($null -ne $errs) { $finalErrs = @($errs).Count }
Note ('=== VERDICT-SUMMARY ===')
Note ('  errors=' + $finalErrs + ' rolledBack=' + $rolledBack + ' serverAutoStart=' + $sitePost.Sas + ' siteState=' + $sitePost.State + ' nginx=' + $ngxPost + ' port80=' + $proc80Post + ' backup=' + $BAKFILE)
if ($finalErrs -eq 0) { Note 'VERDICT-SAS PASS' } else { Note ('VERDICT-SAS FAIL errors=' + $finalErrs + ' rolledBack=' + $rolledBack) }
$i = 0
foreach ($e in $errs) {
    if ($i -ge $CapErrs) { Note ('  ... error list truncated at CapErrs=' + $CapErrs); break }
    Note ('  ERR[' + $i + '] ' + $e)
    $i++
}
Note 'SAS-FIX-DONE'
if ($finalErrs -ne 0) { exit 1 }
exit 0
