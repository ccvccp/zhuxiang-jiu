# READ-ONLY shape probe for C:\backend\.env  (target host: 8.147.66.237 / zyjiu.com).
# Purpose: enumerate the 3 duplicate key lines, their byte offsets, their value fingerprints,
# and the running process shape -- so we can prove whether de-duplication is behaviour-neutral.
#
# Disclosure policy (hard rule): this script emits ONLY key NAMES, value LENGTHS and value
# FINGERPRINTS (sha256 first 16 hex). It never prints a value, never dumps an environment
# block, never reads nssm AppEnvironmentExtra.
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'

$EnvPath = 'C:\backend\.env'

function Fp([string]$s) {
    $b = [Text.Encoding]::UTF8.GetBytes([string]$s)
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash($b)
    $hex = [BitConverter]::ToString($h)
    return ($hex -replace '-', '').Substring(0, 16)
}

function Mask([string]$s) {
    if (-not $s) { return '' }
    return ([regex]'(?i)(secret|password|passwd|token|api[_-]?key|authorization)(\s*[=:]\s*)\S+').Replace($s, '$1$2******')
}

function TS($d) {
    if ($null -eq $d) { return 'NULL' }
    return ([datetime]$d).ToString('yyyy-MM-dd HH:mm:ss')
}

if (-not (Test-Path -LiteralPath $EnvPath)) { throw ('missing ' + $EnvPath) }

# ---- 1. byte shape ----
$bytes = [IO.File]::ReadAllBytes($EnvPath)
$fi = Get-Item -LiteralPath $EnvPath
Write-Host ('file=' + $EnvPath + ' bytes=' + $bytes.Length + ' lastWrite=' + (TS $fi.LastWriteTime))
Write-Host ('sha256=' + (Get-FileHash -Algorithm SHA256 -LiteralPath $EnvPath).Hash)

$bom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
$nonAscii = 0
foreach ($b in $bytes) { if ($b -gt 127) { $nonAscii++ } }
$utf8Valid = $true
try {
    $strict = New-Object Text.UTF8Encoding($false, $true)
    [void]$strict.GetString($bytes)
} catch { $utf8Valid = $false }
$lastByte = -1
if ($bytes.Length -gt 0) { $lastByte = $bytes[$bytes.Length - 1] }
Write-Host ('bom=' + $bom + ' nonAsciiBytes=' + $nonAscii + ' utf8Valid=' + $utf8Valid + ' lastByte=' + $lastByte)

# ---- 2. newline shape: MEASURED, never assumed (mixed CRLF/bare-LF here) ----
# latin1 (28591) is a 1:1 byte<->char bijection, so char offsets == byte offsets exactly.
$text = [Text.Encoding]::GetEncoding(28591).GetString($bytes)
$terms = [regex]::Matches($text, "`r`n|`n|`r")
$crlf = 0; $bareLf = 0; $bareCr = 0
foreach ($m in $terms) {
    if ($m.Value -eq "`r`n") { $crlf++ } elseif ($m.Value -eq "`n") { $bareLf++ } else { $bareCr++ }
}
Write-Host ('terminators total=' + $terms.Count + ' crlf=' + $crlf + ' bareLf=' + $bareLf + ' bareCr=' + $bareCr)

# ---- 3. segments with byte offsets ----
$segs = New-Object System.Collections.ArrayList
$pos = 0
foreach ($m in $terms) {
    [void]$segs.Add([pscustomobject]@{
            Start   = $pos
            Content = $text.Substring($pos, $m.Index - $pos)
            Term    = $m.Value
        })
    $pos = $m.Index + $m.Length
}
if ($pos -lt $text.Length) {
    [void]$segs.Add([pscustomobject]@{ Start = $pos; Content = $text.Substring($pos); Term = '' })
}
Write-Host ('segments=' + $segs.Count)

# ---- 4. classify lines + collect key records ----
$records = New-Object System.Collections.ArrayList
$blank = 0; $comment = 0; $other = 0
for ($i = 0; $i -lt $segs.Count; $i++) {
    $sg = $segs[$i]
    $c = $sg.Content
    $t = $c.Trim()
    if ($t -eq '') { $blank++; continue }
    if ($t.StartsWith('#') -or $t.StartsWith(';')) { $comment++; continue }
    if ($c -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') {
        # capture immediately: any later -replace would clobber $Matches
        $kn = $Matches[1]
        $kv = $Matches[2]
        $tk = 'none'
        if ($sg.Term -eq "`r`n") { $tk = 'crlf' } elseif ($sg.Term -eq "`n") { $tk = 'lf' } elseif ($sg.Term -eq "`r") { $tk = 'cr' }
        [void]$records.Add([pscustomobject]@{
                Line     = ($i + 1)
                Key      = $kn
                ValLen   = $kv.Length
                ValFp    = (Fp $kv)
                Start    = $sg.Start
                Chars    = $c.Length
                TermKind = $tk
                TermLen  = $sg.Term.Length
            })
    } else { $other++ }
}
$distinct = @($records | Select-Object -ExpandProperty Key -Unique).Count
Write-Host ('keyLines=' + $records.Count + ' distinctKeys=' + $distinct + ' duplicateKeyLines=' + ($records.Count - $distinct))
Write-Host ('blank=' + $blank + ' comment=' + $comment + ' other=' + $other)

# ---- 5. duplicate detail (the core deliverable of this probe) ----
$groups = @($records | Group-Object -Property Key | Where-Object { $_.Count -gt 1 })
Write-Host ('duplicateKeyNames=' + $groups.Count)
foreach ($g in $groups) {
    Write-Host ('  key=' + $g.Name + ' occurrences=' + $g.Count)
    $arr = @($g.Group)
    for ($j = 0; $j -lt $arr.Count; $j++) {
        $r = $arr[$j]
        $role = 'dropped'
        if ($j -eq ($arr.Count - 1)) { $role = 'KEEPLAST' }
        Write-Host ('    [' + $role + '] line=' + $r.Line + ' offset=' + $r.Start + ' contentChars=' + $r.Chars + ' term=' + $r.TermKind + ' termLen=' + $r.TermLen + ' valLen=' + $r.ValLen + ' valFp=' + $r.ValFp)
    }
    $sameVal = $true
    foreach ($r in $arr) { if ($r.ValFp -ne $arr[0].ValFp) { $sameVal = $false } }
    Write-Host ('    allOccurrencesSameValue=' + $sameVal)
}

# predicted byte delta for the keep-last strategy (latin1 => chars == bytes, exact)
$excise = 0
foreach ($g in $groups) {
    $arr = @($g.Group)
    for ($j = 0; $j -lt $arr.Count - 1; $j++) { $excise += ($arr[$j].Chars + $arr[$j].TermLen) }
}
Write-Host ('predictedExciseBytes=' + $excise + ' predictedNewBytes=' + ($bytes.Length - $excise))

# ---- 6. watch keys (names + len + fp only) ----
foreach ($wk in @('JWT_SECRET', 'AUTH_MODE', 'PROD_ADMIN_PHONE', 'PROD_ADMIN_PASSWORD', 'ZX_API_PASSWORD')) {
    $hits = @($records | Where-Object { $_.Key -eq $wk })
    if ($hits.Count -eq 0) {
        Write-Host ('  watch ' + $wk + ' hits=0')
    } else {
        foreach ($h in $hits) { Write-Host ('  watch ' + $wk + ' hits=1 line=' + $h.Line + ' len=' + $h.ValLen + ' fp=' + $h.ValFp) }
    }
}

# ---- 7. process shape: does the running service read this .env? ----
$w = Get-CimInstance Win32_Service -Filter "Name='backend8147'" -ErrorAction SilentlyContinue
if (-not $w) {
    Write-Host 'svc=ABSENT'
} else {
    Write-Host ('svc name=' + $w.Name + ' state=' + $w.State + ' startMode=' + $w.StartMode + ' hostPid=' + $w.ProcessId)
    Write-Host ('svc pathName=' + (Mask $w.PathName))
    $hp = 0
    try { $hp = [int]$w.ProcessId } catch { $hp = 0 }
    if ($hp -gt 0) {
        $hpProc = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $hp) -ErrorAction SilentlyContinue
        if ($hpProc) { Write-Host ('host name=' + $hpProc.Name + ' start=' + (TS $hpProc.CreationDate)) }
        $kids = @(Get-CimInstance Win32_Process -Filter ('ParentProcessId=' + $hp) -ErrorAction SilentlyContinue)
        Write-Host ('kidCount=' + $kids.Count)
        foreach ($k in $kids) {
            Write-Host ('  kid pid=' + $k.ProcessId + ' name=' + $k.Name + ' start=' + (TS $k.CreationDate))
            Write-Host ('      cmd=' + (Mask $k.CommandLine))
        }
    }
}

# ---- 8. listener on 8000 ----
$conns = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
Write-Host ('listen8000Count=' + $conns.Count)
foreach ($cn in $conns) { Write-Host ('  ' + $cn.LocalAddress + ':' + $cn.LocalPort + ' pid=' + $cn.OwningProcess) }

# ---- 9. identity ----
$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
$selfIp = ''
if ($os) { $selfIp = [string]$os.MacAddress }
Write-Host ('host=' + $env:COMPUTERNAME + ' now=' + (TS (Get-Date)))

Write-Host 'ENVSHAPE8147-DONE'
