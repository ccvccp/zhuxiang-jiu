# t24 READ-ONLY service probe for 39.107.43.149 (zxjiu.com).
# AUTHORIZATION SCOPE: read-only qualification only. Restarting nginx is NOT authorized
# ("produce a qualification, then the user decides whether to restart").
# This script therefore contains no Start/Stop/Restart/Set/New/Remove of any service,
# process, file or registry key. The only mutating surface is its own stdout.
#
# Hypotheses to discriminate:
#   H1 nginx is not running at all (missing / stopped / crashed) -> no 443 listener,
#      port 80 taken over by the IIS default site.
#   H2 nginx is running but its 443 server block is broken or its cert is missing.
#      A broken server block would STILL leave a 443 listener, so "no listener" refutes H2.
#   H3 IIS (W3SVC) owns 80 and/or 443, shadowing or replacing nginx.
#   H4 nginx was never installed on this box; the site has always been served by IIS.
#
# The decisive discriminator is section [7/9]: an in-machine loopback HTTP probe.
#   loopback also fails/refused  -> truly nothing listening -> H1
#   loopback succeeds while the outside times out -> listener exists, the block is
#     Windows Firewall or the Aliyun security group -> H2/firewall

$ErrorActionPreference = 'Continue'

# ---- output budget caps (proven in td12b; never use Get-WinEvent here) ----
$CapSvc   = 30
$CapProc  = 20
$CapPort  = 40
$CapLine  = 40
$CapTask  = 12
$CapRule  = 20
$CapItem  = 24

# ---- hardcoded path whitelist (no parameter-derived concatenation: forbid #8) ----
$DIST    = 'C:\www\dist'
$IISROOT = 'C:\inetpub\wwwroot'
$APPCMD  = "$env:windir\System32\inetsrv\appcmd.exe"
$APPHOST = "$env:windir\System32\inetsrv\config\applicationHost.config"
$NGXROOTS = @('C:\www\nginx', 'C:\nginx', 'C:\Program Files\nginx', 'C:\tools\nginx', 'C:\www\nginx-1.24.0')
$WANTPORTS = @(80, 443, 8080, 8443, 2222, 8200, 3000, 5000, 9000)
$PAGES = @('index.html', 'login.html', 'activity.html', 'activity-detail.html', 'xiaozhu-voice.html')

$sha = [System.Security.Cryptography.SHA256]::Create()

function Note([string]$s) { Write-Output $s }

function Redact([string]$s) {
    # mandatory #1: mask credentials before anything reaches stdout
    if (-not $s) { return '' }
    $t = [regex]::Replace($s, '(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization|private[_-]?key)\s*[:=]?\s*\S+', '<REDACTED>')
    if ($t.Length -gt 240) { $t = $t.Substring(0, 240) + '...' }
    return $t
}

function Get-Sha16([string]$path) {
    try {
        $b = [IO.File]::ReadAllBytes($path)
        return (([BitConverter]::ToString($sha.ComputeHash($b))) -replace '-', '').Substring(0, 16)
    } catch { return 'ERR' }
}

function FInfo([string]$p) {
    if (Test-Path -LiteralPath $p) {
        $f = Get-Item -LiteralPath $p -Force
        return ('exists=True bytes=' + $f.Length + ' mtime=' + $f.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
    }
    return 'exists=False'
}

function Tail([string]$p, [int]$n) {
    try {
        $all = [IO.File]::ReadAllText($p)
        $ls = ($all -split "`n")
        $take = @($ls | Select-Object -Last $n)
        foreach ($l in $take) { Note ('    ' + (Redact $l.TrimEnd())) }
        Note ('    (shown ' + $take.Count + ' of ' + $ls.Count + ' lines)')
    } catch { Note ('    TAIL-ERROR: ' + (Redact $_.Exception.Message)) }
}

function Get-Listeners {
    # returns normalized objects: Addr / Port / Pid / Proc. Prefers the CIM cmdlet,
    # falls back to parsing netstat -ano so a cmdlet absence cannot fake "no listeners".
    $pm = @{}
    try { Get-CimInstance Win32_Process | ForEach-Object { $pm[[string]$_.ProcessId] = $_.Name } } catch { }
    $out = @()
    $src = 'unknown'
    try {
        $L = @(Get-NetTCPConnection -State Listen -ErrorAction Stop)
        if ($L.Count -gt 0) { $src = 'Get-NetTCPConnection' }
        foreach ($c in $L) {
            $pid2 = [string]$c.OwningProcess
            $nm = ''; if ($pm.ContainsKey($pid2)) { $nm = $pm[$pid2] }
            $out += [pscustomobject]@{ Addr = [string]$c.LocalAddress; Port = [int]$c.LocalPort; Pid = $pid2; Proc = $nm }
        }
    } catch { $out = @() }
    if ($out.Count -eq 0) {
        try {
            $ns = @(netstat -ano -p tcp 2>$null | Select-String 'LISTENING')
            $ns += @(netstat -ano -p tcpv6 2>$null | Select-String 'LISTENING')
            if ($ns.Count -gt 0) { $src = 'netstat-fallback' }
            foreach ($ln in $ns) {
                $f = @(($ln.ToString().Trim() -split '\s+') | Where-Object { $_ })
                if ($f.Count -ge 5 -and $f[1] -match '^(.+):(\d+)$') {
                    $pid2 = $f[4]
                    $nm = ''; if ($pm.ContainsKey($pid2)) { $nm = $pm[$pid2] }
                    $out += [pscustomobject]@{ Addr = $Matches[1]; Port = [int]$Matches[2]; Pid = $pid2; Proc = $nm }
                }
            }
        } catch { }
    }
    return @($out), $src
}

function Get-Stamp {
    # zero-write self-attestation: recomputed before and after the whole probe.
    # Deliberately EXCLUDES log sizes/mtimes -- those move on their own and would
    # produce a false unchanged=False.
    $sv = @()
    try {
        $sv = @(Get-CimInstance Win32_Service | Where-Object { $_.Name -match '(?i)nginx|w3svc|was$|redis|backend|nssm|visual|iisadmin' } | Sort-Object Name | ForEach-Object { $_.Name + ':' + $_.State + ':' + $_.StartMode })
    } catch { }
    $lp = @()
    try { $lp = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | ForEach-Object { $_.LocalPort } | Sort-Object -Unique) } catch { }
    $cf = ''
    if (Test-Path -LiteralPath 'C:\www\nginx\conf\nginx.conf') { $cf = (Get-Sha16 'C:\www\nginx\conf\nginx.conf') }
    $dc = -1
    if (Test-Path -LiteralPath $DIST) { $dc = @(Get-ChildItem -LiteralPath $DIST -Force).Count }
    return (($sv -join '|') + '#' + ($lp -join ',') + '#' + $cf + '#' + $dc)
}

Note '=== t24 READ-ONLY SERVICE PROBE (39.107.43.149 / zxjiu.com) ==='
$stamp0 = Get-Stamp
Note ('stamp0=' + $stamp0)

# ---------------- [0/9] IDENTITY ----------------
Note ''
Note '=== [0/9] IDENTITY ==='
try {
    $os = Get-CimInstance Win32_OperatingSystem
    $cs = Get-CimInstance Win32_ComputerSystem
    Note ('  hostname=' + $env:COMPUTERNAME)
    Note ('  os=' + $os.Caption + ' | ver=' + $os.Version + ' | build=' + $os.BuildNumber + ' | arch=' + $os.OSArchitecture)
    Note ('  installType=' + (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -Name InstallationType -ErrorAction SilentlyContinue).InstallationType)
    $lb = $os.LastBootUpTime
    Note ('  lastBoot=' + $lb.ToString('yyyy-MM-dd HH:mm:ss') + ' | uptimeMin=' + [int]((Get-Date) - $lb).TotalMinutes)
    Note ('  psVersion=' + $PSVersionTable.PSVersion.ToString() + ' | whoami=' + (whoami) + ' | domain=' + $cs.Domain)
} catch { Note ('  IDENTITY-ERROR: ' + (Redact $_.Exception.Message)) }

# ---------------- [1/9] SERVICES ----------------
Note ''
Note '=== [1/9] SERVICES ==='
try {
    $allSvc = @(Get-CimInstance Win32_Service)
    Note ('  svcTotal=' + $allSvc.Count + ' | svcRunning=' + @($allSvc | Where-Object { $_.State -eq 'Running' }).Count)
    $hits = @($allSvc | Where-Object { ($_.Name + ' ' + $_.DisplayName + ' ' + $_.PathName) -match '(?i)nginx|w3svc|was$|redis|backend|nssm|visual|iisadmin|httpd' })
    Note ('  matched=' + $hits.Count + ' (capped ' + $CapSvc + ')')
    foreach ($s in ($hits | Sort-Object Name | Select-Object -First $CapSvc)) {
        $pn = [string]$s.PathName
        if ($pn.Length -gt 110) { $pn = $pn.Substring(0, 110) + '...' }
        Note ('    ' + $s.Name + ' | ' + $s.State + ' | ' + $s.StartMode + ' | runAs=' + $s.StartName + ' | pid=' + $s.ProcessId + ' | exitCode=' + $s.ExitCode)
        Note ('        path=' + (Redact $pn))
    }
} catch { Note ('  SERVICES-ERROR: ' + (Redact $_.Exception.Message)) }

# ---------------- [2/9] PROCESSES ----------------
Note ''
Note '=== [2/9] PROCESSES ==='
try {
    $procs = @(Get-CimInstance Win32_Process)
    Note ('  procTotal=' + $procs.Count)
    $ph = @($procs | Where-Object { ($_.Name + ' ' + $_.CommandLine) -match '(?i)nginx|w3wp|inetinfo|iisexpress|node|python|redis|nssm|httpd' })
    Note ('  matched=' + $ph.Count + ' (capped ' + $CapProc + ')')
    foreach ($p in ($ph | Sort-Object Name | Select-Object -First $CapProc)) {
        $cd = ''
        try { if ($p.CreationDate) { $cd = $p.CreationDate.ToString('yyyy-MM-dd HH:mm:ss') } } catch { }
        $ep = [string]$p.ExecutablePath
        if ($ep.Length -gt 90) { $ep = $ep.Substring(0, 90) + '...' }
        Note ('    ' + $p.Name + ' | pid=' + $p.ProcessId + ' | ppid=' + $p.ParentProcessId + ' | created=' + $cd)
        Note ('        exe=' + (Redact $ep))
    }
} catch { Note ('  PROCESSES-ERROR: ' + (Redact $_.Exception.Message)) }

# ---------------- [3/9] LISTENERS ----------------
Note ''
Note '=== [3/9] LISTENERS ==='
$LSRC = 'unknown'
$LST = @()
try {
    $LST, $LSRC = Get-Listeners
    Note ('  source=' + $LSRC + ' | listenTotal=' + $LST.Count)
    foreach ($wp in @(80, 443)) {
        $own = @($LST | Where-Object { $_.Port -eq $wp })
        if ($own.Count -eq 0) {
            Note ('  >>> PORT ' + $wp + ': NO-LISTENER')
        } else {
            foreach ($o in $own) { Note ('  >>> PORT ' + $wp + ': LISTENING addr=' + $o.Addr + ' pid=' + $o.Pid + ' proc=' + $o.Proc) }
        }
    }
    $want = @($LST | Where-Object { $WANTPORTS -contains $_.Port } | Sort-Object Port)
    Note ('  wantPortHits=' + $want.Count)
    foreach ($o in $want) { Note ('    ' + $o.Addr + ':' + $o.Port + ' pid=' + $o.Pid + ' proc=' + $o.Proc) }
    Note ('  --- full listen list (capped ' + $CapPort + ') ---')
    foreach ($o in ($LST | Sort-Object Port, Addr | Select-Object -First $CapPort)) { Note ('    ' + $o.Addr + ':' + $o.Port + ' pid=' + $o.Pid + ' proc=' + $o.Proc) }
} catch { Note ('  LISTENERS-ERROR: ' + (Redact $_.Exception.Message)) }
$has443 = (@($LST | Where-Object { $_.Port -eq 443 }).Count -gt 0)
$has80  = (@($LST | Where-Object { $_.Port -eq 80 }).Count -gt 0)

# ---------------- [4/9] IIS ----------------
Note ''
Note '=== [4/9] IIS ==='
$iisRunning = $false
try {
    foreach ($n in @('W3SVC', 'WAS', 'IISADMIN')) {
        $sv = Get-CimInstance Win32_Service -Filter ("Name='" + $n + "'") -ErrorAction SilentlyContinue
        if ($sv) {
            Note ('  svc ' + $n + ' | ' + $sv.State + ' | ' + $sv.StartMode + ' | pid=' + $sv.ProcessId)
            if ($n -eq 'W3SVC' -and $sv.State -eq 'Running') { $iisRunning = $true }
        } else { Note ('  svc ' + $n + ' | NOT-INSTALLED') }
    }
} catch { Note ('  IIS-SVC-ERROR: ' + (Redact $_.Exception.Message)) }
try {
    if (Test-Path -LiteralPath $APPCMD) {
        Note ('  appcmd=' + (FInfo $APPCMD))
        $sites = @(cmd /c "`"$APPCMD`" list site" 2>&1)
        Note ('  --- appcmd list site (' + $sites.Count + ' lines, capped ' + $CapTask + ') ---')
        foreach ($l in ($sites | Select-Object -First $CapTask)) { Note ('    ' + (Redact ([string]$l))) }
        $apps = @(cmd /c "`"$APPCMD`" list app" 2>&1)
        Note ('  --- appcmd list app (' + $apps.Count + ' lines, capped ' + $CapTask + ') ---')
        foreach ($l in ($apps | Select-Object -First $CapTask)) { Note ('    ' + (Redact ([string]$l))) }
        $vds = @(cmd /c "`"$APPCMD`" list vdir" 2>&1)
        Note ('  --- appcmd list vdir (' + $vds.Count + ' lines, capped ' + $CapTask + ') ---')
        foreach ($l in ($vds | Select-Object -First $CapTask)) { Note ('    ' + (Redact ([string]$l))) }
    } else { Note '  appcmd=exists=False (IIS role probably absent)' }
} catch { Note ('  APPCMD-ERROR: ' + (Redact $_.Exception.Message)) }
try {
    Import-Module WebAdministration -ErrorAction Stop
    $ws = @(Get-Website)
    Note ('  --- Get-Website (' + $ws.Count + ') ---')
    foreach ($w in ($ws | Select-Object -First $CapTask)) {
        $bl = (@($w.Bindings.Collection | ForEach-Object { $_.Protocol + '=' + $_.bindingInformation }) -join ' ; ')
        Note ('    name=' + $w.Name + ' | state=' + $w.State + ' | id=' + $w.Id)
        Note ('        bindings=' + (Redact $bl))
        Note ('        physicalPath=' + (Redact ([string]$w.PhysicalPath)))
    }
} catch { Note ('  Get-Website unavailable: ' + (Redact $_.Exception.Message)) }
Note ('  applicationHost.config | ' + (FInfo $APPHOST) + ' | sha16=' + (Get-Sha16 $APPHOST))

# ---------------- [5/9] NGINX ----------------
Note ''
Note '=== [5/9] NGINX ==='
$ngExe = ''
$ngConf = ''
$ngProcCount = 0
try {
    $ngProcCount = @(Get-CimInstance Win32_Process -Filter "Name='nginx.exe'").Count
    Note ('  nginxProcCount=' + $ngProcCount)
    foreach ($r in $NGXROOTS) {
        if (-not (Test-Path -LiteralPath $r)) { Note ('  root ' + $r + ' | exists=False'); continue }
        $ex = @(Get-ChildItem -LiteralPath $r -Filter nginx.exe -Recurse -Depth 2 -Force -ErrorAction SilentlyContinue | Select-Object -First 3)
        Note ('  root ' + $r + ' | exists=True | items=' + @(Get-ChildItem -LiteralPath $r -Force -ErrorAction SilentlyContinue).Count + ' | nginxExe=' + $ex.Count)
        foreach ($e in $ex) {
            $fv = ''
            try { $fv = [string]$e.VersionInfo.FileVersion } catch { }
            Note ('    exe=' + $e.FullName + ' | bytes=' + $e.Length + ' | fileVer=' + $fv + ' | mtime=' + $e.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
            if (-not $ngExe) { $ngExe = $e.FullName }
        }
        $cf = Join-Path $r 'conf\nginx.conf'
        if (Test-Path -LiteralPath $cf) { Note ('    conf=' + (FInfo $cf) + ' | sha16=' + (Get-Sha16 $cf)); if (-not $ngConf) { $ngConf = $cf } }
    }
} catch { Note ('  NGINX-SCAN-ERROR: ' + (Redact $_.Exception.Message)) }
$listen443Conf = 0
$listen80Conf = 0
$certAllExist = $true
$certCount = 0
try {
    if ($ngConf) {
        # NOTE: deliberately does NOT spawn "nginx -v/-t"; version comes from the PE
        # resource read above, so this section stays strictly read-only.
        $conf = [IO.File]::ReadAllText($ngConf)
        Note ('  --- conf analysis: ' + $ngConf + ' (chars=' + $conf.Length + ') ---')
        $prefix = Split-Path (Split-Path $ngConf -Parent) -Parent
        $listen443Conf = ([regex]::Matches($conf, '(?im)^\s*listen\s+[^\n;]*443')).Count
        $listen80Conf  = ([regex]::Matches($conf, '(?im)^\s*listen\s+[^\n;]*\b80\b')).Count
        $sn = @([regex]::Matches($conf, '(?im)^\s*server_name\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique -First 10)
        $rt = @([regex]::Matches($conf, '(?im)^\s*(?:root|alias)\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique -First 10)
        $inc = @([regex]::Matches($conf, '(?im)^\s*include\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -First 10)
        Note ('  listen443=' + $listen443Conf + ' | listen80=' + $listen80Conf + ' | serverNameHits=' + $sn.Count + ' | rootHits=' + $rt.Count + ' | includeHits=' + $inc.Count)
        foreach ($x in $sn) { Note ('    server_name: ' + (Redact $x)) }
        foreach ($x in $rt) { Note ('    root/alias : ' + (Redact $x) + ' | ' + (FInfo $x)) }
        # expand includes one level: vhosts usually live in conf.d\*.conf, and a
        # main-conf listen443 count of 0 would otherwise be a false "H2 refuted".
        $incFiles = @()
        foreach ($i in $inc) {
            $ip = $i
            if (-not [IO.Path]::IsPathRooted($ip)) { $ip = Join-Path $prefix ($ip -replace '/', '\') }
            $g = @(Get-ChildItem -Path $ip -Force -ErrorAction SilentlyContinue | Select-Object -First $CapItem)
            if ($g.Count -gt 0) { $incFiles += $g }
            elseif (Test-Path -LiteralPath $ip -PathType Leaf) { $incFiles += (Get-Item -LiteralPath $ip -Force) }
        }
        $incFiles = @($incFiles | Sort-Object FullName -Unique)
        Note ('  --- include expansion: ' + $incFiles.Count + ' files (capped ' + $CapItem + ') ---')
        foreach ($f in ($incFiles | Select-Object -First $CapItem)) {
            try {
                $t = [IO.File]::ReadAllText($f.FullName)
                $l4 = ([regex]::Matches($t, '(?im)^\s*listen\s+[^\n;]*443')).Count
                $l8 = ([regex]::Matches($t, '(?im)^\s*listen\s+[^\n;]*\b80\b')).Count
                $listen443Conf += $l4
                $listen80Conf += $l8
                $sn2 = @([regex]::Matches($t, '(?im)^\s*server_name\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique -First 6)
                $rt2 = @([regex]::Matches($t, '(?im)^\s*(?:root|alias)\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique -First 6)
                Note ('    ' + $f.FullName + ' | bytes=' + $f.Length + ' | listen443=' + $l4 + ' | listen80=' + $l8)
                foreach ($x in $sn2) { Note ('        server_name: ' + (Redact $x)) }
                foreach ($x in $rt2) { Note ('        root/alias : ' + (Redact $x) + ' | ' + (FInfo $x)) }
            } catch { Note ('    ' + $f.FullName + ' | READ-ERROR: ' + (Redact $_.Exception.Message)) }
        }
        Note ('  TOTAL listen443=' + $listen443Conf + ' | TOTAL listen80=' + $listen80Conf)
        # ssl_certificate paths: existence is the H2 discriminator
        $certPaths = @([regex]::Matches($conf, '(?im)^\s*ssl_certificate\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique -First 6)
        foreach ($f in ($incFiles | Select-Object -First $CapItem)) {
            try { $certPaths += @([regex]::Matches([IO.File]::ReadAllText($f.FullName), '(?im)^\s*ssl_certificate\s+([^;]+);') | ForEach-Object { $_.Groups[1].Value.Trim() }) } catch { }
        }
        $certPaths = @($certPaths | Select-Object -Unique -First 6)
        $certCount = $certPaths.Count
        Note ('  ssl_certificate refs=' + $certCount)
        foreach ($c in $certPaths) {
            $cp = $c
            if (-not [IO.Path]::IsPathRooted($cp)) { $cp = Join-Path $prefix ($cp -replace '/', '\') }
            $ok = Test-Path -LiteralPath $cp -PathType Leaf
            if (-not $ok) { $certAllExist = $false }
            Note ('    cert: ' + (Redact $cp) + ' | exists=' + $ok + $(if ($ok) { ' | ' + (FInfo $cp) } else { '' }))
        }
        if ($certCount -eq 0) { $certAllExist = $false }
        # bounded, redacted tail of the nginx logs
        $logDir = Join-Path $prefix 'logs'
        foreach ($lg in @('error.log', 'access.log')) {
            $lp = Join-Path $logDir $lg
            Note ('  --- log ' + $lp + ' | ' + (FInfo $lp) + ' ---')
            if ($lg -eq 'error.log') { Tail $lp $CapLine }
        }
    } else { Note '  nginx.conf NOT FOUND in any candidate root' }
} catch { Note ('  NGINX-CONF-ERROR: ' + (Redact $_.Exception.Message)) }

# ================= [6/9] CONTENT ROOTS =================
Note ''
Note '=== [6/9] CONTENT ROOTS ==='
$distPageOk = 0
$iisPageOk = 0
foreach ($root in @($DIST, $IISROOT)) {
    if (Test-Path -LiteralPath $root) {
        $ic = @(Get-ChildItem -LiteralPath $root -Force).Count
        Note ('  root ' + $root + ' | exists=True items=' + $ic)
        foreach ($pg in $PAGES) {
            $pp = Join-Path $root $pg
            $fi = FInfo $pp
            $sh = ''; if ($fi -notlike 'exists=False*') { $sh = ' | sha16=' + (Get-Sha16 $pp) }
            if ($root -eq $DIST -and $fi -notlike 'exists=False*') { $distPageOk++ }
            if ($root -eq $IISROOT -and $fi -notlike 'exists=False*') { $iisPageOk++ }
            Note ('    ' + $pg + ' | ' + $fi + $sh)
        }
    } else { Note ('  root ' + $root + ' | exists=False') }
}
Note ('  pageCoverage dist=' + $distPageOk + '/' + $PAGES.Count + ' iisroot=' + $iisPageOk + '/' + $PAGES.Count)

# ================= [7/9] LOOPBACK HTTP (the decisive discriminator) =================
Note ''
Note '=== [7/9] LOOPBACK HTTP ==='
# Why raw HttpWebRequest instead of Invoke-WebRequest -Headers @{Host=...}:
# on .NET Framework (PS 5.1) "Host" is a restricted header and Invoke-WebRequest throws
# ArgumentException. Setting .Host on the request object is the supported path.
# Bonus: a 404/500 raises WebException but $_.Exception.Response is still populated, so
# we can read the real status, length and body of an error page.
[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12 -bor [System.Net.SecurityProtocolType]::Tls11 -bor [System.Net.SecurityProtocolType]::Tls
# Scoped TLS bypass. security-hard-coded.md forbids disabling TLS verification as a way to
# "make an error go away"; here the target is this machine's own protocol stack and the
# question is "is anything listening / what does it answer", which a self-signed or
# SAN-mismatched cert must not be allowed to obscure. The callback therefore returns $true
# ONLY for loopback hosts and defers to the default decision for everything else.
[System.Net.ServicePointManager]::ServerCertificateValidationCallback = {
    param($sender, $cert, $chain, $errs)
    $h = ''
    try { if ($sender -and $sender.RequestUri) { $h = $sender.RequestUri.Host } } catch { }
    if ($h -eq '127.0.0.1' -or $h -eq 'localhost' -or $h -eq '[::1]') { return $true }
    return ($errs -eq [System.Net.Security.SslPolicyErrors]::None)
}

function Probe([string]$url, [string]$hostHdr) {
    $tag = $url + $(if ($hostHdr) { ' [Host: ' + $hostHdr + ']' } else { '' })
    $ok = $false; $code = 0; $blen = -1; $bsha = ''
    try {
        $req = [System.Net.HttpWebRequest]::Create($url)
        $req.Timeout = 10000; $req.ReadWriteTimeout = 10000
        $req.AllowAutoRedirect = $false
        $req.UserAgent = 't24-readonly-probe'
        if ($hostHdr) { $req.Host = $hostHdr }
        $resp = $req.GetResponse()
    } catch [System.Net.WebException] {
        $resp = $_.Exception.Response
        if (-not $resp) {
            Note ('  ' + $tag)
            Note ('    NO-RESPONSE | exc=' + $_.Exception.GetType().Name + ' | msg=' + (Redact ($_.Exception.Message)))
            Note ('    -> nothing on this port answered (refused/unreachable/TLS-handshake-fail)')
            $script:PROBE_RESULT = $false
            return
        }
    } catch {
        Note ('  ' + $tag)
        Note ('    EXC=' + $_.Exception.GetType().Name + ' | msg=' + (Redact ($_.Exception.Message)))
        $script:PROBE_RESULT = $false
        return
    }
    try {
        $code = [int]$resp.StatusCode
        $ms = New-Object System.IO.MemoryStream
        $st = $resp.GetResponseStream(); $st.CopyTo($ms)
        $bs = $ms.ToArray()
        $blen = $bs.Length
        if ($blen -gt 0) { $bsha = (([BitConverter]::ToString($sha.ComputeHash($bs))) -replace '-', '').Substring(0, 16) }
        $srv = ''; try { $srv = [string]$resp.Headers['Server'] } catch { }
        $title = ''
        if ($blen -gt 0) {
            $txt = [Text.Encoding]::UTF8.GetString($bs)
            $m = [regex]::Match($txt, '(?is)<title[^>]*>(.*?)</title>')
            if ($m.Success) { $title = $m.Groups[1].Value.Trim(); if ($title.Length -gt 60) { $title = $title.Substring(0, 60) + '...' } }
        }
        $ok = ($code -ge 200 -and $code -lt 400)
        Note ('  ' + $tag)
        Note ('    status=' + $code + ' | bytes=' + $blen + ' | sha16=' + $(if ($bsha) { $bsha } else { 'n/a' }) + ' | Server=' + $(if ($srv) { (Redact $srv) } else { 'none' }) + ' | title=' + $(if ($title) { (Redact $title) } else { 'none' }))
        Note ('    -> ' + $(if ($ok) { 'ANSWERED-OK' } else { 'ANSWERED-BAD-STATUS' }))
    } catch { Note ('  ' + $tag); Note ('    READ-ERROR: ' + (Redact $_.Exception.Message)) }
    finally { try { $resp.Close() } catch { } }
    $script:PROBE_RESULT = $ok
}

# Probe() emits its report through Note (= Write-Output), so its verdict CANNOT come back on
# the pipeline: `$x = Probe ...` would capture every Note line into $x, print nothing, and
# leave $x holding an array instead of a boolean. Hand the verdict back via script scope.
$script:PROBE_RESULT = $false; Probe 'http://127.0.0.1/' '';           $lb80Ok  = $script:PROBE_RESULT
$script:PROBE_RESULT = $false; Probe 'http://127.0.0.1/' 'zxjiu.com';  $lb80hOk = $script:PROBE_RESULT
$script:PROBE_RESULT = $false; Probe 'https://127.0.0.1/' '';          $lb443Ok = $script:PROBE_RESULT
$script:PROBE_RESULT = $false; Probe 'http://127.0.0.1/index.html' ''; $lbIdxOk = $script:PROBE_RESULT
Note ('  loopbackSummary http80=' + $lb80Ok + ' http80+Host=' + $lb80hOk + ' https443=' + $lb443Ok + ' http80/index.html=' + $lbIdxOk)

# ================= [8/9] FIREWALL (host side only) =================
Note ''
Note '=== [8/9] FIREWALL ==='
try {
    foreach ($pr in @(Get-NetFirewallProfile)) {
        Note ('  profile ' + $pr.Name + ' | Enabled=' + $pr.Enabled + ' | DefaultInboundAction=' + $pr.DefaultInboundAction + ' | DefaultOutboundAction=' + $pr.DefaultOutboundAction)
    }
    # Do NOT pipe every rule through Get-NetFirewallPortFilter one by one: with a few hundred
    # rules that costs 30-60s and risks blowing the invocation timeout. Filter ports first.
    $pf = @(Get-NetFirewallPortFilter | Where-Object { $_.LocalPort -contains '443' -or $_.LocalPort -contains '80' })
    Note ('  portFiltersMatching80or443=' + $pf.Count)
    $shown = 0
    foreach ($p in $pf) {
        if ($shown -ge $CapRule) { Note ('  (capped at ' + $CapRule + ' rules, ' + ($pf.Count - $shown) + ' more not shown)'); break }
        try {
            $r = $p | Get-NetFirewallRule
            Note ('  rule ' + (Redact $r.DisplayName) + ' | Enabled=' + $r.Enabled + ' | Action=' + $r.Action + ' | Direction=' + $r.Direction + ' | Profile=' + $r.Profile + ' | ports=' + ($p.LocalPort -join ','))
            $shown++
        } catch { }
    }
    if ($shown -eq 0) { Note '  NO host firewall rule matches local port 80 or 443' }
} catch { Note ('  FIREWALL-ERROR: ' + (Redact $_.Exception.Message)) }
Note '  NOTE: the Aliyun security group lives OUTSIDE this machine and is invisible to this probe.'
Note '        External 443 DROP can still be caused by the SG; query it separately from the PC side.'

# ================= [9/9] VERDICT =================
Note ''
Note '=== [9/9] VERDICT ==='
$stamp1 = Get-Stamp
$unchanged = ($stamp0 -eq $stamp1)

# Normalize the variables that CHUNK C only assigns inside its "conf found" branch, so an
# absent nginx.conf cannot be silently read as a real value by the decision tree below.
$confScanned = [bool]$ngConf
$ngExeFound  = [bool]$ngExe
if ($null -eq $ngProcCount)    { $ngProcCount = 0 }
if ($null -eq $listen443Conf)  { $listen443Conf = -1 }
if ($null -eq $listen80Conf)   { $listen80Conf = -1 }
if ($null -eq $certCount)      { $certCount = -1 }
if ($null -eq $certAllExist)   { $certAllExist = $false }
if ($null -eq $iisRunning)     { $iisRunning = $false }
if ($null -eq $has443)         { $has443 = $false }
if ($null -eq $has80)          { $has80 = $false }

# who actually owns the two ports (from the listener table collected in [3/9])
$own443 = ''; $own80 = ''
foreach ($e in $LST) {
    if ($e.Port -eq 443 -and -not $own443) { $own443 = $e.Proc + '/pid' + $e.Pid + '@' + $e.Addr }
    if ($e.Port -eq 80  -and -not $own80)  { $own80  = $e.Proc + '/pid' + $e.Pid + '@' + $e.Addr }
}

Note ('  has443Listener=' + $has443 + ' | owner443=' + $(if ($own443) { $own443 } else { 'none' }))
Note ('  has80Listener='  + $has80  + ' | owner80='  + $(if ($own80)  { $own80 }  else { 'none' }))
Note ('  nginxExeFound=' + $ngExeFound + ' | nginxExe=' + $(if ($ngExe) { (Redact $ngExe) } else { 'none' }) + ' | nginxProcCount=' + $ngProcCount)
Note ('  nginxConfScanned=' + $confScanned + ' | conf=' + $(if ($ngConf) { (Redact $ngConf) } else { 'none' }))
Note ('  confListen443=' + $listen443Conf + ' | confListen80=' + $listen80Conf + ' | certRefs=' + $certCount + ' | certAllExist=' + $certAllExist)
Note ('  iisRunning=' + $iisRunning + ' | listenerSource=' + $LSRC)
Note ('  loopback80=' + $lb80Ok + ' | loopback80WithHostHeader=' + $lb80hOk + ' | loopback443=' + $lb443Ok + ' | loopbackIndex=' + $lbIdxOk)
Note ('  pageCoverage dist=' + $distPageOk + '/' + $PAGES.Count + ' iisroot=' + $iisPageOk + '/' + $PAGES.Count)

# Decision tree. Order matters: "nginx not running / never installed" is the root cause and
# takes precedence over "IIS answers 80", which is only a symptom of that vacancy.
$q = 'INCONCLUSIVE'
$why = 'no branch matched; read the sections above'
if (-not $ngExeFound -and $ngProcCount -eq 0) {
    $q = 'H4-NGINX-ABSENT'; $why = 'no nginx.exe in any candidate root and no nginx process: this box has never served the site with nginx'
} elseif ($ngProcCount -eq 0 -and -not $has443) {
    $q = 'H1-NGINX-DOWN'; $why = 'nginx.exe exists but no nginx process and nothing listens on 443: the site is down because nginx is not running'
} elseif ($ngProcCount -eq 0 -and $has443) {
    $q = 'H3-IIS-SHADOW'; $why = 'nginx is not running yet 443 is held by another process: whatever owns 443 is not nginx'
} elseif ($has443 -and -not $lb443Ok) {
    $q = 'H2-NGINX-UP-443-BROKEN'; $why = '443 has a listener but an in-machine loopback request to it failed: the server block or its cert is broken, not the network path'
} elseif ($has443 -and $lb443Ok) {
    $q = 'FIREWALL-OR-SG-BLOCK'; $why = 'loopback over 443 answered fine while the public internet times out: the listener is healthy, the block is Windows Firewall or the Aliyun security group'
} elseif (-not $has443 -and $iisRunning -and $has80) {
    $q = 'H3-IIS-SHADOW'; $why = 'nginx is running but IIS owns 80 and nothing listens on 443: IIS is shadowing the site'
} elseif (-not $has443) {
    $q = 'H2-NGINX-UP-443-BROKEN'; $why = 'nginx is running but has no 443 listener at all: its 443 server block is missing, commented out or failed to load'
}
Note ('  reason=' + $why)

Note ('  stamp0=' + $stamp0)
Note ('  stamp1=' + $stamp1)
Note ('  unchanged=' + $unchanged)
Note '  No state was modified. Restarting nginx remains NOT authorized by this probe.'

if (-not $unchanged) {
    Note ''
    Note 'VERDICT-SVCPROBE FAIL: the before/after state stamps differ, so this run cannot claim to have been read-only. Treat every conclusion above as untrustworthy until the difference is explained.'
    Note '=== SVCPROBE-DONE ==='
    exit 1
}
if ($q -eq 'INCONCLUSIVE') {
    Note ''
    Note 'VERDICT-SVCPROBE FAIL: the probe ran read-only and cleanly, but the evidence did not resolve to one of H1/H2/H3/H4/firewall. Report the sections above verbatim instead of guessing.'
    Note '=== SVCPROBE-DONE ==='
    exit 1
}
Note ''
Note ('VERDICT-SVCPROBE PASS: qualifier=' + $q + ' | unchanged=True | ' + $why)
Note '=== SVCPROBE-DONE ==='
exit 0
