# trae_probe_sas.ps1 -- READ-ONLY probe on the zxjiu.com host 39.107.43.149.
#
# PURPOSE: measure exactly what would grab TCP/80 after a host reboot, so the
# serverAutoStart fix can be scoped to the minimum and verified against reality instead of
# against memory. NOTHING IS WRITTEN, NOTHING IS STOPPED, NOTHING IS CONFIGURED. Every
# section below is a read. There is no rollback because there is no change.
#
# WHY THIS PROBE EXISTS: t27b stopped the IIS site "Default Web Site" and t27c started
# nginx8147, so TCP/80 is held by nginx now. But that is a RUNTIME state only. On the next
# host reboot W3SVC (start type Automatic) comes up, reads applicationHost.config, and
# auto-starts every <site> element carrying serverAutoStart="true" -- which puts the IIS
# http/*:80 binding back on port 80, ahead of nginx8147 (an nssm-wrapped service whose
# retry interval was measured at roughly 4m16s). The user has authorized fixing this.
#
# WHY THE FIX IS NOT WRITTEN YET: the number of <site> elements, their ids, their current
# serverAutoStart values and their bindings are UNKNOWN to this repository. They are
# measured here first. Hardcoding them from memory is exactly how the earlier false-green
# port-80 gate happened (Get-PortListeners returned empty for every port).
#
# WHY netstat.exe IS THE PRIMARY PORT SOURCE: a previous read-only probe threw a
# CimJobException while querying a port and flipped a fully-correct run to INCONCLUSIVE.
# netstat is a plain executable and cannot raise a CIM job exception.
#
# WHY THE REGISTRY IS THE START-TYPE SOURCE: `sc.exe qc` prints localized labels, so
# nothing may gate on parsing it. HKLM\SYSTEM\CurrentControlSet\Services\<name>\Start is a
# language-neutral DWORD (2=Automatic, 3=Manual, 4=Disabled). sc.exe output is still
# printed, capped, as corroborating evidence only.
#
# All target paths are a HARDCODED WHITELIST; nothing is parameterized, so there is no
# path-traversal surface (security-hardcoded 1.8).
# 100% ASCII, bounded output, closing sentinel self-attesting "not truncated".

$ErrorActionPreference = 'Continue'

$APPHOST   = 'C:\Windows\System32\inetsrv\config\applicationHost.config'
$APPCMD    = 'C:\Windows\System32\inetsrv\appcmd.exe'
$NETSTAT   = 'C:\Windows\System32\netstat.exe'
$NETSH     = 'C:\Windows\System32\netsh.exe'
$SC        = 'C:\Windows\System32\sc.exe'
$BAKDIR    = 'C:\ProgramData\zxjiu-backup'
$DIST      = 'C:\www\dist'
$SITENAME  = 'Default Web Site'
$DISTFILES = @('activity.html', 'activity-detail.html', 'xiaozhu-voice.html')
$SVCS      = @('W3SVC', 'WAS', 'nginx8147')

$CapNative  = 26
$CapSc      = 16
$CapUrlacl  = 20
$CapBackup  = 20
$CapSites   = 8
$CapBinding = 8
$CapAppcmd  = 30

$SectionsDone = 0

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

# Port listeners via netstat only. EndsWith(':' + $port) on the BARE local-address token, so
# :80 cannot match :8080. It must not be a regex: $parts comes from ($ln.Trim() -split '\s+'),
# so $parts[1] carries NO leading space, and the older -notmatch (' :' + $port + '$') never
# matched anything -- that was the false-green bug fixed in b8534028.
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
    # function boundary. Callers MUST assign it bare ($p = Get-PortListeners 80); wrapping the
    # CALL in @(...) double-wraps it and .Count becomes a constant 1.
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

function Get-RegVal($obj, [string]$name) {
    if ($null -eq $obj) { return 'NOOBJ' }
    $pr = $obj.PSObject.Properties[$name]
    if ($null -eq $pr) { return 'ABSENT' }
    return [string]$pr.Value
}

Note '=== [1/7] applicationHost.config facts ==='
$af = Get-FileFacts $APPHOST
Note ('  exists=' + $af.Exists + ' bytes=' + $af.Bytes + ' sha16=' + $af.Sha16 + ' mtime=' + $af.Mtime)
Note ('  NOTE: t27b measured bytes=47122 sha16=4C8FAA5FBF4814BA. A different value means the')
Note ('        file changed since then -- report it, do not assume which change it was.')
$SectionsDone++

Note '=== [2/7] every <site> in applicationHost.config: name / id / serverAutoStart / bindings ==='
$siteElements = 0
try {
    $txt = [IO.File]::ReadAllText($APPHOST)
    $siteRe = '(?s)<site\s+name="([^"]+)"\s+id="(\d+)"([^>]*?)(/>|>(.*?)</site>)'
    $ms = [regex]::Matches($txt, $siteRe)
    $siteElements = $ms.Count
    Note ('  siteElements=' + $siteElements)
    $i = 0
    foreach ($m in $ms) {
        if ($i -ge $CapSites) { Note ('  ... truncated at CapSites=' + $CapSites); break }
        $nm    = $m.Groups[1].Value
        $idv   = $m.Groups[2].Value
        $attrs = $m.Groups[3].Value
        $body  = $m.Groups[5].Value
        if ($null -eq $body) { $body = '' }
        $sas = 'ABSENT(iis-default-is-true)'
        $mm = [regex]::Match($attrs, 'serverAutoStart\s*=\s*"([^"]+)"')
        if ($mm.Success) { $sas = $mm.Groups[1].Value }
        $isTarget = ''
        if ($nm -eq $SITENAME) { $isTarget = '  <== TARGET' }
        Note ('  --- site[' + $i + '] name="' + $nm + '" id=' + $idv + ' serverAutoStart=' + $sas + $isTarget)
        Note ('      rawAttrs=' + $attrs.Trim())
        $bl = @([regex]::Matches($body, '<binding\s+protocol="([^"]+)"\s+bindingInformation="([^"]+)"'))
        Note ('      bindingCount=' + $bl.Count)
        $j = 0
        foreach ($b in $bl) {
            if ($j -ge $CapBinding) { Note ('      ... bindings truncated at CapBinding=' + $CapBinding); break }
            Note ('      binding[' + $j + '] protocol=' + $b.Groups[1].Value + ' info="' + $b.Groups[2].Value + '"')
            $j++
        }
        $i++
    }
} catch {
    Note ('  PARSE-ERR ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message)
}
$SectionsDone++

Note '=== [3/7] appcmd live view (cross-check against the file parse above) ==='
$r3a = Invoke-Native $APPCMD @('list', 'site')
Show-Native 'appcmd list site' $r3a $CapNative
$r3b = Invoke-Native $APPCMD @('list', 'site', $SITENAME, '/text:*')
Show-Native ('appcmd list site "' + $SITENAME + '" /text:*') $r3b $CapAppcmd
$SectionsDone++

Note '=== [4/7] services: state (Get-Service) + start type (registry DWORD, language-neutral) ==='
$STARTMAP = @{ '0' = 'Boot'; '1' = 'System'; '2' = 'Automatic'; '3' = 'Manual'; '4' = 'Disabled'; '5' = 'AutoDelayed' }
foreach ($svc in $SVCS) {
    $st = 'QUERY-FAILED'
    try {
        $s = Get-Service -Name $svc -ErrorAction Stop
        $st = [string]$s.Status
    } catch { $st = 'NOT-FOUND|' + $_.Exception.GetType().Name }
    $regKey = 'HKLM:\SYSTEM\CurrentControlSet\Services\' + $svc
    $startTxt = 'QUERY-FAILED'
    $delayed = 'ABSENT'
    $binPath = 'ABSENT'
    try {
        $p = Get-ItemProperty -LiteralPath $regKey -ErrorAction Stop
        $dv = Get-RegVal $p 'Start'
        if ($STARTMAP.ContainsKey($dv)) { $startTxt = $dv + '=' + $STARTMAP[$dv] } else { $startTxt = $dv + '=UNMAPPED' }
        $delayed = Get-RegVal $p 'DelayedAutoStart'
        $binPath = Get-RegVal $p 'ImagePath'
    } catch { $startTxt = 'REG-ERR|' + $_.Exception.GetType().Name }
    Note ('  svc=' + $svc + ' state=' + $st + ' startType=' + $startTxt + ' delayedAutoStart=' + $delayed)
    Note ('    ImagePath=' + $binPath)
}
Note '  --- corroborating sc.exe qc output (informational ONLY, labels are localized) ---'
foreach ($svc in $SVCS) {
    $r4 = Invoke-Native $SC @('qc', $svc)
    Show-Native ('sc qc ' + $svc) $r4 $CapSc
}
$SectionsDone++

Note '=== [5/7] who holds TCP/80 and TCP/443 right now (netstat is the primary source) ==='
$p80 = Get-PortListeners 80
Show-Port 'port80' $p80
$p443 = Get-PortListeners 443
Show-Port 'port443' $p443
Note ('  SUMMARY listeners80=' + @($p80).Count + ' listeners443=' + @($p443).Count)
try {
    $corr = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object { $_.LocalPort -eq 80 -or $_.LocalPort -eq 443 })
    Note ('  corroboration Get-NetTCPConnection listen80or443=' + $corr.Count + ' (failure here never flips a verdict)')
    $k = 0
    foreach ($c in $corr) {
        if ($k -ge $CapNative) { break }
        Note ('    corr: ' + $c.LocalAddress + ':' + $c.LocalPort + ' pid=' + $c.OwningProcess)
        $k++
    }
} catch {
    Note ('  corroboration UNAVAILABLE ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message)
}
$SectionsDone++

Note '=== [6/7] backup dir state (the fix must back up applicationHost.config here FIRST) ==='
if (Test-Path -LiteralPath $BAKDIR) {
    Note ('  bakDir exists=True path=' + $BAKDIR)
    try {
        $items = @(Get-ChildItem -LiteralPath $BAKDIR -Force -ErrorAction Stop)
        Note ('  itemCount=' + $items.Count)
        $i = 0
        foreach ($it in $items) {
            if ($i -ge $CapBackup) { Note ('  ... truncated at CapBackup=' + $CapBackup); break }
            if ($it.PSIsContainer) {
                Note ('    [dir ] ' + $it.Name + ' mtime=' + $it.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
            } else {
                Note ('    [file] ' + $it.Name + ' bytes=' + $it.Length + ' mtime=' + $it.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
            }
            $i++
        }
    } catch { Note ('  LIST-ERR ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message) }
} else {
    Note ('  bakDir exists=False path=' + $BAKDIR + '  <== the fix must create it before writing')
}
Note '  --- existing applicationHost backups anywhere under bakDir ---'
if (Test-Path -LiteralPath $BAKDIR) {
    try {
        $hb = @(Get-ChildItem -LiteralPath $BAKDIR -Recurse -Force -File -ErrorAction Stop | Where-Object { $_.Name -like 'applicationHost*' })
        Note ('  appHostBackupCount=' + $hb.Count)
        $i = 0
        foreach ($h in $hb) {
            if ($i -ge $CapBackup) { Note ('  ... truncated'); break }
            $hf = Get-FileFacts $h.FullName
            Note ('    ' + $h.FullName + ' bytes=' + $hf.Bytes + ' sha16=' + $hf.Sha16)
            $i++
        }
    } catch { Note ('  SCAN-ERR ' + $_.Exception.GetType().Name + ' | ' + $_.Exception.Message) }
} else {
    Note '  appHostBackupCount=0 (bakDir missing)'
}
$SectionsDone++

Note '=== [7/7] other paths to port 80: http.sys urlacl + dist content readback ==='
$r7 = Invoke-Native $NETSH @('http', 'show', 'urlacl')
Note ('  netsh http show urlacl exitCode=' + $r7.ExitCode + ' totalLines=' + @($r7.Out).Count)
$hits80 = @()
foreach ($ln in $r7.Out) { if ($ln -match ':80') { $hits80 += $ln.Trim() } }
Note ('  urlaclLinesMentioning80=' + $hits80.Count)
$i = 0
foreach ($ln in $hits80) {
    if ($i -ge $CapUrlacl) { Note ('    ... truncated at CapUrlacl=' + $CapUrlacl); break }
    Note ('    | ' + $ln)
    $i++
}
Note '  --- C:\www\dist readback (t27a output; must still be the post-patch content) ---'
foreach ($f in $DISTFILES) {
    $fp = Join-Path $DIST $f
    $ff = Get-FileFacts $fp
    Note ('  ' + $f + ' exists=' + $ff.Exists + ' bytes=' + $ff.Bytes + ' sha16=' + $ff.Sha16 + ' mtime=' + $ff.Mtime)
}
Note '  EXPECTED post-t27a: activity.html bytes=30361 sha16=CFB0D6634C58F2DD /'
Note '                      activity-detail.html bytes=43037 sha16=3A114C112CE190D0 /'
Note '                      xiaozhu-voice.html bytes=226647 sha16=8ABC34674A6AA67A'
$SectionsDone++

Note ('sectionsCompleted=' + $SectionsDone + '/7 siteElements=' + $siteElements + ' listeners80=' + @($p80).Count)
Note 'SAS-PROBE-DONE'
