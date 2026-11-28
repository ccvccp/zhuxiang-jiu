# trae_probe_sas2.ps1 -- READ-ONLY follow-up to trae_sasfix.ps1 on host 39.107.43.149.
#
# WHY THIS EXISTS: the fix run reported VERDICT-SAS FAIL on exactly one assertion,
#   site.serverAutoStart.after got=true want=false
# while the file-level assertion on the same host in the same run reported
#   PASS FILE persisted serverAutoStart = false     (rawAttrs="serverAutoStart="false"")
# Two readers of the same change disagreed, so the run rolled the attribute back to true.
# Neither reader can be trusted until the disagreement is explained.
#
# THE SUSPECT: Get-SiteFacts reads `appcmd list site "Default Web Site" /text:*` and takes the
# LAST line matching ^\s*serverAutoStart\s*:\s*"..."$ . That expansion is 165 lines long and
# the first probe only printed 30 of them, so it is unknown how many lines match and which
# schema node each belongs to. If more than one matches, the last one may describe a default
# rather than this site -- the same class of defect as the Get-PortListeners empty-true bug
# already fixed in commit b8534028.
#
# THIS FILE CHANGES NOTHING. It has no appcmd set, no service cmdlet, no file write.
# It answers five questions:
#   1. what is on disk right now, by regex AND by an independent XML DOM read
#   2. what does the direct form `appcmd list site <name> /text:serverAutoStart` say
#   3. EVERY line of the /text:* expansion that mentions serverAutoStart, with its index
#   4. what a freshly constructed Microsoft.Web.Administration.ServerManager reports
#   5. whether services, ports and the three published pages are still untouched
#
# 100% ASCII, bounded output, closing sentinel PROBE2-DONE.

$ErrorActionPreference = 'Stop'

$SITENAME = 'Default Web Site'
$APPCMD   = 'C:\Windows\System32\inetsrv\appcmd.exe'
$APPHOST  = 'C:\Windows\System32\inetsrv\config\applicationHost.config'
$SMR      = 'C:\Windows\System32\inetsrv\Microsoft.Web.Administration.dll'
$NETSTAT  = 'C:\Windows\System32\netstat.exe'
$BAKDIR   = 'C:\ProgramData\zxjiu-backup'
$DIST     = 'C:\www\dist'
$DISTFILES = @('activity.html', 'activity-detail.html', 'xiaozhu-voice.html')

# The pre-fix baseline of applicationHost.config, measured twice (probe + fix PRE section).
$EXP = @{
    BaseBytes = 47122
    BaseSha16 = '4C8FAA5FBF4814BA'
    SiteElements = 1
    SiteId = 1
    Bindings = 'http/*:80:'
    SiteState = 'Stopped'
    W3Svc = 'Running'
    Was = 'Running'
    Nginx = 'Running'
    Port80Proc = 'nginx'
}
$EXPDIST = @{
    'activity.html'        = @{ Bytes = 30361;  Sha16 = 'CFB0D6634C58F2DD' }
    'activity-detail.html' = @{ Bytes = 43037;  Sha16 = '3A114C112CE190D0' }
    'xiaozhu-voice.html'   = @{ Bytes = 226647; Sha16 = '8ABC34674A6AA67A' }
}

$CapNative = 20
$CapSas    = 20
$CapBak    = 20

function Note([string]$s) { Write-Output $s }

$sha = [System.Security.Cryptography.SHA256]::Create()
function Get-Sha256Hex([byte[]]$b) { return (([BitConverter]::ToString($sha.ComputeHash($b))) -replace '-', '') }

function Get-FileFacts([string]$p) {
    $o = @{ Exists = $false; Bytes = -1; Sha16 = 'NOFILE'; Mtime = 'NOFILE' }
    if (-not (Test-Path -LiteralPath $p)) { return $o }
    try {
        $b = [IO.File]::ReadAllBytes($p)
        $o.Exists = $true; $o.Bytes = $b.Length
        $o.Sha16 = (Get-Sha256Hex $b).Substring(0, 16)
        $o.Mtime = (Get-Item -LiteralPath $p).LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')
    } catch { $o.Sha16 = 'READERR' }
    return $o
}

# $ArgList, never $Args -- $args is an automatic variable and shadowing it once produced a
# silent no-op. EAP relaxed for the call only: under Stop a 2>&1 merge aborts the run.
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

# netstat is the primary port source: a CimJobException once flipped a fully correct run to
# INCONCLUSIVE. Bare assignment at the call site; never wrap the CALL in @(...).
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
    return , $rows
}

function Show-Port([string]$label, $rows) {
    if (@($rows).Count -eq 0) { Note ('  ' + $label + ': NO-LISTENER'); return }
    $i = 0
    foreach ($x in $rows) {
        if ($i -ge $CapNative) { Note ('  ... truncated at CapNative=' + $CapNative); break }
        Note ('  ' + $label + ': ' + $x.Proto + ' ' + $x.Local + ' LISTENING pid=' + $x.ProcId + ' proc=' + $x.ProcName)
        $i++
    }
}

function Get-SvcState([string]$name) {
    try { return [string](Get-Service -Name $name -ErrorAction Stop).Status }
    catch { return 'QUERY-FAILED' }
}

$SITE_RE = '(?s)<site\s+name="([^"]+)"\s+id="(\d+)"([^>]*?)(/>|>(.*?)</site>)'

Note '=== [1/6] applicationHost.config on disk right now ==='
$af = Get-FileFacts $APPHOST
Note ('  exists=' + $af.Exists + ' bytes=' + $af.Bytes + ' sha16=' + $af.Sha16 + ' mtime=' + $af.Mtime)
Note ('  preFixBaseline bytes=' + $EXP.BaseBytes + ' sha16=' + $EXP.BaseSha16)
Note ('  matchesBaseline=' + ($af.Bytes -eq $EXP.BaseBytes -and $af.Sha16 -eq $EXP.BaseSha16))
Note ('  byteDeltaVsBaseline=' + ($af.Bytes - $EXP.BaseBytes))
if (Test-Path -LiteralPath $BAKDIR) {
    $baks = @(Get-ChildItem -LiteralPath $BAKDIR -File -ErrorAction SilentlyContinue | Sort-Object Name)
    Note ('  bakDir itemCount=' + $baks.Count)
    $i = 0
    foreach ($f in $baks) {
        if ($i -ge $CapBak) { Note ('    ... truncated at CapBak=' + $CapBak); break }
        $bf = Get-FileFacts $f.FullName
        Note ('    ' + $f.Name + ' bytes=' + $bf.Bytes + ' sha16=' + $bf.Sha16)
        $i++
    }
} else { Note '  bakDir MISSING' }

Note '=== [2/6] file reader A: regex over <site> elements ==='
$txt = [IO.File]::ReadAllText($APPHOST)
$ms = [regex]::Matches($txt, $SITE_RE)
Note ('  siteElements=' + $ms.Count)
$idx = 0
foreach ($m in $ms) {
    $ra = $m.Groups[3].Value.Trim()
    $sas = 'ABSENT'
    $mm = [regex]::Match($ra, 'serverAutoStart\s*=\s*"([^"]+)"')
    if ($mm.Success) { $sas = $mm.Groups[1].Value }
    Note ('  regex[' + $idx + '] name="' + $m.Groups[1].Value + '" id=' + $m.Groups[2].Value + ' serverAutoStart=' + $sas)
    Note ('           rawAttrs="' + $ra + '"')
    $idx++
}

Note '=== [3/6] file reader B: XML DOM (independent of the regex above) ==='
try {
    $xd = New-Object System.Xml.XmlDocument
    $xd.Load($APPHOST)
    $ns = @(Select-Xml -Xml $xd -XPath '//sites/site' -ErrorAction Stop)
    Note ('  xmlSiteCount=' + $ns.Count)
    $j = 0
    foreach ($n in $ns) {
        if ($j -ge 8) { Note '  ... xml truncated at 8'; break }
        $el = $n.Node
        $xa = $el.GetAttribute('serverAutoStart')
        if ($xa -eq '') { $xa = 'ABSENT' }
        $binds = @($el.SelectNodes('bindings/binding') | ForEach-Object { $_.GetAttribute('protocol') + '/*:' + $_.GetAttribute('bindingInformation') })
        Note ('  xml[' + $j + '] name="' + $el.GetAttribute('name') + '" id=' + $el.GetAttribute('id') + ' serverAutoStart=' + $xa + ' bindings=' + ($binds -join ','))
        $j++
    }
} catch {
    Note ('  XML-READ-ERR ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message)
}

Note '=== [4/6] appcmd: direct property form vs /text:* expansion ==='
Show-Native 'appcmd list site' (Invoke-Native $APPCMD @('list', 'site')) $CapNative

$direct = Invoke-Native $APPCMD @('list', 'site', $SITENAME, '/text:serverAutoStart')
Show-Native 'appcmd /text:serverAutoStart' $direct $CapNative

$full = Invoke-Native $APPCMD @('list', 'site', $SITENAME, '/text:*')
$total = @($full.Out).Count
Note ('  appcmd /text:* exitCode=' + $full.ExitCode + ' totalLines=' + $total)
$hits = 0
$k = 0
foreach ($ln in $full.Out) {
    if ($ln -match 'serverAutoStart') {
        $hits++
        if ($hits -le $CapSas) {
            $anch = 'NO'
            if ($ln -match '^\s*serverAutoStart\s*:\s*"([^"]+)"\s*$') { $anch = 'YES' }
            Note ('    hit[' + $k + '] anchoredRegexMatches=' + $anch + ' || ' + $ln.Trim())
        }
    }
    $k++
}
Note ('  linesMentioningServerAutoStart=' + $hits + ' (cap shown=' + $CapSas + ')')
# What the OLD assertion would have returned: the last anchored match, or the default.
$oldVal = 'QUERY-FAILED'
foreach ($ln in $full.Out) {
    if ($ln -match '^\s*serverAutoStart\s*:\s*"([^"]+)"\s*$') { $oldVal = $Matches[1] }
}
Note ('  OLD-ASSERTION-WOULD-RETURN=' + $oldVal)

Note '=== [5/6] ServerManager + Get-WebConfigurationProperty (fresh readers) ==='
$smVal = 'NOT-TRIED'; $smState = 'NOT-TRIED'; $smBind = 'NOT-TRIED'; $smErr = ''
try {
    Add-Type -Path $SMR -ErrorAction Stop
    $sm = New-Object Microsoft.Web.Administration.ServerManager
    $site = $null
    foreach ($s in $sm.Sites) { if ($s.Name -eq $SITENAME) { $site = $s; break } }
    if ($null -eq $site) { $smErr = 'SITE-NOT-FOUND' }
    else {
        $attr = $site.GetAttribute('serverAutoStart')
        $smVal = [string]$attr.Value + ' (type=' + $attr.Value.GetType().Name + ')'
        $smState = [string]$site.State
        $bl = @()
        foreach ($bd in $site.Bindings) { $bl += ($bd.Protocol + '/*:' + ($bd.BindingInformation -replace '^:', '')) }
        $smBind = ($bl -join ',')
    }
    $sm.Dispose()
} catch { $smErr = $_.Exception.GetType().Name + ' | ' + $_.Exception.Message }
Note ('  serverManager serverAutoStart=' + $smVal + ' state=' + $smState + ' bindings=' + $smBind + $(if ($smErr) { ' ERR=' + $smErr } else { '' }))

$gwVal = 'NOT-TRIED'; $gwErr = ''
try {
    Import-Module WebAdministration -ErrorAction Stop
    $v = Get-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' -Filter ("system.applicationHost/sites/site[@name='" + $SITENAME + "']") -Name 'serverAutoStart' -ErrorAction Stop
    if ($null -eq $v) { $gwVal = 'NULL' } else { $gwVal = [string]$v + ' (type=' + $v.GetType().Name + ')' }
} catch { $gwErr = $_.Exception.GetType().Name + ' | ' + $_.Exception.Message }
Note ('  getWebConfigurationProperty=' + $gwVal + $(if ($gwErr) { ' ERR=' + $gwErr } else { '' }))

Note '=== [6/6] nothing moved: services, ports, three published pages ==='
$w3 = Get-SvcState 'W3SVC'; $was = Get-SvcState 'WAS'; $ngx = Get-SvcState 'nginx8147'
Note ('  svc W3SVC=' + $w3 + ' (expected ' + $EXP.W3Svc + ') | WAS=' + $was + ' (expected ' + $EXP.Was + ') | nginx8147=' + $ngx + ' (expected ' + $EXP.Nginx + ')')
$p80 = Get-PortListeners 80
$p443 = Get-PortListeners 443
Show-Port 'port80' $p80
Show-Port 'port443' $p443
$o80 = 'NONE'
if (@($p80).Count -gt 0) { $o80 = @($p80)[0].ProcName }
Note ('  port80Owner=' + $o80 + ' (expected ' + $EXP.Port80Proc + ') listeners80=' + @($p80).Count + ' listeners443=' + @($p443).Count)
foreach ($n in $DISTFILES) {
    $fp = $DIST + '\' + $n
    $ff = Get-FileFacts $fp
    $exp = $EXPDIST[$n]
    $ok = ($ff.Bytes -eq $exp.Bytes -and $ff.Sha16 -eq $exp.Sha16)
    Note ('  dist ' + $n + ' bytes=' + $ff.Bytes + ' sha16=' + $ff.Sha16 + ' matchesT27d=' + $ok)
}

Note '=== SUMMARY ==='
Note ('  fileBytes=' + $af.Bytes + ' fileSha16=' + $af.Sha16 + ' regexSites=' + $ms.Count)
Note ('  appcmdDirectExit=' + $direct.ExitCode + ' appcmdFullLines=' + $total + ' sasHits=' + $hits + ' oldAssertion=' + $oldVal)
Note ('  serverManager=' + $smVal + ' gwc=' + $gwVal)
Note ('  services=' + $w3 + '/' + $was + '/' + $ngx + ' port80=' + $o80)
Note 'PROBE2-DONE'
exit 0
