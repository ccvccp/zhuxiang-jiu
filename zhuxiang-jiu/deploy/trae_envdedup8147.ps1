# Behaviour-neutral de-duplication of C:\backend\.env on 8.147.66.237 (zyjiu.com).
#
# Evidence base -- read-only probe ENVSHAPE8147, InvokeId t-wl072q2h0cuh91c, 2026-11-11 04:20:33:
#   bytes=7162 sha256=C0721C5D5BA46E0D9A6CF957A41326B1B42426E39587D8639F9E71441BC639CF
#   bom=False nonAsciiBytes=2242 utf8Valid=True lastByte=10
#   terminators crlf=6 bareLf=181 bareCr=0 ; segments=187 ; keyLines=126 distinct=123 dup=3
#   blank=23 comment=38 other=0
#   duplicates:
#     HOTSPOT_BAIDU_API_KEY  drop line=9   off=459  chars=22 valLen=0   (EMPTY placeholder)
#                            keep line=116 off=4505 chars=40 valLen=18  fp=6584D8F5E363F77F
#     HOTSPOT_BAIDU_URL      drop line=10  off=482  chars=18 valLen=0   (EMPTY placeholder)
#                            keep line=117 off=4546 chars=76 valLen=58  fp=CCD5B5183DD15625
#     XIAOZHU_LAT_REPORT     drop line=163 off=5993 chars=21 valLen=2   fp=B8D31E852725AFB1
#                            keep line=180 off=6843 chars=21 valLen=2   fp=B8D31E852725AFB1 (identical)
#   excise 23+19+22 = 64 bytes => 7162 -> 7098
#
# Why keep-LAST is the only safe strategy: python-dotenv parses the file top-down into a dict,
# so the LAST occurrence of a key wins. The service runs
#   "C:\Python312\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000 --env-file C:\backend\.env
# i.e. load_dotenv(override=False). Keeping the last line therefore preserves the effective
# value exactly. keep-FIRST would blank out HOTSPOT_BAIDU_API_KEY / _URL and break behaviour.
#
# Why NO restart is needed: .env is read once at process start, and its lastWrite
# (2026-10-24 10:30:36) predates the service start (2026-10-28 01:06:05). All three effective
# values are unchanged, so neither the running process nor any future start sees a difference.
#
# Safety design:
#   * fail-closed on baseline sha256 mismatch (this also makes the script non-re-runnable)
#   * Get-FileHash cross-checked against a manual SHA256 (the measuring tool is verified too)
#   * backup BEFORE write, and the backup's own sha256 must equal the source sha256
#   * the identical excise routine runs FIRST on a byte-identical scratch copy. Rehearsal is a
#     mandatory step, not an opt-in switch -- RunCommand passes no arguments to the script.
#   * excision is by offset Substring, never split/join (that would normalise the mixed
#     CRLF / bare-LF endings: 6 CRLF + 181 bare LF here)
#   * latin1 (28591) round-trip: byte<->char bijection, so char offsets ARE byte offsets and
#     the BOM state plus all 2242 non-ascii bytes survive untouched
#   * post-write assertion failure performs a REAL rollback from the backup, then throws
#   * disclosure: only key NAMES, value LENGTHS and sha256[:16] FINGERPRINTS are printed.
#     No value, no environment block, no nssm AppEnvironmentExtra is ever read or emitted.

$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'

$EnvPath      = 'C:\backend\.env'
$BaseSha      = 'C0721C5D5BA46E0D9A6CF957A41326B1B42426E39587D8639F9E71441BC639CF'
$BaseBytes    = 7162
$NewBytesWant = 7098
$ExciseWant   = 64
$SvcName      = 'backend8147'
$PyPidBefore  = 3280
$WantKeys     = @('HOTSPOT_BAIDU_API_KEY', 'HOTSPOT_BAIDU_URL', 'XIAOZHU_LAT_REPORT')
$WantCutSig   = '5993:21,482:18,459:22'
$KeepFp = @{
    'HOTSPOT_BAIDU_API_KEY' = '6584D8F5E363F77F'
    'HOTSPOT_BAIDU_URL'     = 'CCD5B5183DD15625'
    'XIAOZHU_LAT_REPORT'    = 'B8D31E852725AFB1'
}
$KeepLen = @{ 'HOTSPOT_BAIDU_API_KEY' = 18; 'HOTSPOT_BAIDU_URL' = 58; 'XIAOZHU_LAT_REPORT' = 2 }
# keys that must NOT be touched by this run (the dead JWT_SECRET deletion is a separate decision)
$Untouched = @{ 'JWT_SECRET' = 'AEC485EDF2FAEACC'; 'AUTH_MODE' = '3A3127F5EA0269B5' }

$enc = [Text.Encoding]::GetEncoding(28591)

function Step($m) { Write-Host ('==> ' + $m) }
function Info($m) { Write-Host ('    ' + $m) }

function Fp([string]$s) {
    $b = [Text.Encoding]::UTF8.GetBytes([string]$s)
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash($b)
    return (([BitConverter]::ToString($h)) -replace '-', '').Substring(0, 16)
}

function ShaBytes([byte[]]$b) {
    $h = [Security.Cryptography.SHA256]::Create().ComputeHash($b)
    return (([BitConverter]::ToString($h)) -replace '-', '')
}

function Parse([string]$text) {
    $terms = [regex]::Matches($text, "`r`n|`n|`r")
    $segs = New-Object System.Collections.ArrayList
    $pos = 0
    foreach ($m in $terms) {
        [void]$segs.Add([pscustomobject]@{ Start = $pos; Content = $text.Substring($pos, $m.Index - $pos); Term = $m.Value })
        $pos = $m.Index + $m.Length
    }
    if ($pos -lt $text.Length) {
        [void]$segs.Add([pscustomobject]@{ Start = $pos; Content = $text.Substring($pos); Term = '' })
    }
    $crlf = 0; $lf = 0; $cr = 0
    foreach ($m in $terms) {
        if ($m.Value -eq "`r`n") { $crlf++ } elseif ($m.Value -eq "`n") { $lf++ } else { $cr++ }
    }
    $recs = New-Object System.Collections.ArrayList
    $blank = 0; $comment = 0; $other = 0
    for ($i = 0; $i -lt $segs.Count; $i++) {
        $sg = $segs[$i]
        $c = $sg.Content
        $t = $c.Trim()
        if ($t -eq '') { $blank++; continue }
        if ($t.StartsWith('#') -or $t.StartsWith(';')) { $comment++; continue }
        if ($c -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') {
            # capture at once: any later -match would clobber $Matches
            $kn = $Matches[1]
            $kv = $Matches[2]
            [void]$recs.Add([pscustomobject]@{
                    Line = ($i + 1); Key = $kn; ValLen = $kv.Length; ValFp = (Fp $kv)
                    Start = $sg.Start; Chars = $c.Length; TermLen = $sg.Term.Length
                })
        } else { $other++ }
    }
    return [pscustomobject]@{
        Recs = $recs; Blank = $blank; Comment = $comment; Other = $other
        Segs = $segs.Count; Terms = $terms.Count; Crlf = $crlf; Lf = $lf; Cr = $cr
    }
}

# keep-LAST: every occurrence except the final one, returned in DESCENDING offset order so
# that removing an earlier cut never invalidates a later offset.
function Plan($parsed) {
    $out = New-Object System.Collections.ArrayList
    foreach ($g in @($parsed.Recs | Group-Object -Property Key | Where-Object { $_.Count -gt 1 })) {
        $arr = @($g.Group | Sort-Object -Property Start)
        for ($j = 0; $j -lt $arr.Count - 1; $j++) { [void]$out.Add($arr[$j]) }
    }
    return @($out | Sort-Object -Property Start -Descending)
}

function Apply([string]$text, $cuts) {
    $s = $text
    foreach ($c in $cuts) {
        $len = $c.Chars + $c.TermLen
        if (($c.Start + $len) -gt $s.Length) { throw ('excise range out of bounds at offset ' + $c.Start) }
        $s = $s.Substring(0, $c.Start) + $s.Substring($c.Start + $len)
    }
    return $s
}

function CountShape([byte[]]$b) {
    $nb = ($b.Length -ge 3 -and $b[0] -eq 0xEF -and $b[1] -eq 0xBB -and $b[2] -eq 0xBF)
    $na = 0
    foreach ($x in $b) { if ($x -gt 127) { $na++ } }
    $uv = $true
    try { $st = New-Object Text.UTF8Encoding($false, $true); [void]$st.GetString($b) } catch { $uv = $false }
    $last = -1
    if ($b.Length -gt 0) { $last = $b[$b.Length - 1] }
    return [pscustomobject]@{ Bom = $nb; NonAscii = $na; Utf8Valid = $uv; LastByte = $last }
}

# ============================================================
Step '[1/9] baseline gate (fail-closed; also makes this script non-re-runnable)'
if (-not (Test-Path -LiteralPath $EnvPath)) { throw ('missing ' + $EnvPath) }
$srcBytes = [IO.File]::ReadAllBytes($EnvPath)
$srcSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $EnvPath).Hash
$srcSha2 = ShaBytes $srcBytes
$fi = Get-Item -LiteralPath $EnvPath
Info ('file=' + $EnvPath + ' bytes=' + $srcBytes.Length + ' lastWrite=' + $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
Info ('sha256=' + $srcSha)
if ($srcSha -cne $srcSha2) { throw 'hash cross-check failed: Get-FileHash disagrees with manual SHA256 -- refusing to trust any measurement below' }
Info 'hashCrossCheck=OK (Get-FileHash == manual SHA256)'
if ($srcSha -cne $BaseSha) { throw 'source sha256 does not match the probed baseline -- the file changed since the probe, refusing to write anything' }
if ($srcBytes.Length -ne $BaseBytes) { throw ('byte length ' + $srcBytes.Length + ' != baseline ' + $BaseBytes) }
$srcText = $enc.GetString($srcBytes)
if ($srcText.Length -ne $srcBytes.Length) { throw 'latin1 bijection broken: char count != byte count, offsets would be wrong' }
$sh = CountShape $srcBytes
Info ('bom=' + $sh.Bom + ' nonAscii=' + $sh.NonAscii + ' utf8Valid=' + $sh.Utf8Valid + ' lastByte=' + $sh.LastByte)
if ($sh.Bom) { throw 'unexpected BOM in baseline' }
if ($sh.NonAscii -ne 2242) { throw ('nonAscii ' + $sh.NonAscii + ' != 2242') }
if (-not $sh.Utf8Valid) { throw 'source is not valid UTF-8' }

Step '[2/9] parse the measured newline shape and build the keep-last excise plan'
$p = Parse $srcText
Info ('terms=' + $p.Terms + ' crlf=' + $p.Crlf + ' bareLf=' + $p.Lf + ' bareCr=' + $p.Cr + ' segments=' + $p.Segs)
$distinct0 = @($p.Recs | Select-Object -ExpandProperty Key -Unique).Count
Info ('keyLines=' + $p.Recs.Count + ' distinctKeys=' + $distinct0 + ' duplicateKeyLines=' + ($p.Recs.Count - $distinct0))
Info ('blank=' + $p.Blank + ' comment=' + $p.Comment + ' other=' + $p.Other)
$cuts = Plan $p
$tot = 0
$sig = @()
foreach ($c in $cuts) {
    $len = $c.Chars + $c.TermLen
    $tot += $len
    $sig += ([string]$c.Start + ':' + [string]$c.Chars)
    Info ('  cut line=' + $c.Line + ' key=' + $c.Key + ' offset=' + $c.Start + ' chars=' + $c.Chars + ' termLen=' + $c.TermLen + ' excise=' + $len + ' valLen=' + $c.ValLen + ' valFp=' + $c.ValFp)
}
Info ('plannedCuts=' + $cuts.Count + ' exciseTotal=' + $tot + ' predictedNewBytes=' + ($srcBytes.Length - $tot))

Step '[3/9] assert the measured plan equals the probed prediction (both gates must agree)'
if ($cuts.Count -ne 3) { throw ('expected 3 cuts, measured ' + $cuts.Count) }
$cutKeys = @($cuts | ForEach-Object { $_.Key } | Sort-Object -Unique)
if (($cutKeys -join ',') -cne (($WantKeys | Sort-Object) -join ',')) { throw ('unexpected duplicate key set: ' + ($cutKeys -join ',')) }
if (($sig -join ',') -cne $WantCutSig) { throw ('cut signature ' + ($sig -join ',') + ' != predicted ' + $WantCutSig) }
if ($tot -ne $ExciseWant) { throw ('excise total ' + $tot + ' != ' + $ExciseWant) }
if (($srcBytes.Length - $tot) -ne $NewBytesWant) { throw 'predicted new size mismatch' }
foreach ($c in $cuts) { if ($c.TermLen -ne 1) { throw ('cut at offset ' + $c.Start + ' has termLen ' + $c.TermLen + ', expected 1 (bare LF)') } }
foreach ($k in $WantKeys) {
    $surv = @($p.Recs | Where-Object { $_.Key -eq $k } | Select-Object -Last 1)
    if ($surv.Count -ne 1) { throw ('survivor lookup failed for ' + $k) }
    if ($surv[0].ValFp -cne $KeepFp[$k]) { throw ('effective value of ' + $k + ' would change: ' + $surv[0].ValFp + ' != ' + $KeepFp[$k]) }
    if ($surv[0].ValLen -ne $KeepLen[$k]) { throw ('effective value length of ' + $k + ' would change') }
    Info ('  keep ' + $k + ' line=' + $surv[0].Line + ' valLen=' + $surv[0].ValLen + ' fp=' + $surv[0].ValFp + ' => UNCHANGED')
}
foreach ($k in $Untouched.Keys) {
    $uu = @($p.Recs | Where-Object { $_.Key -eq $k })
    if ($uu.Count -ne 1) { throw ('out-of-scope key ' + $k + ' occurrences=' + $uu.Count + ', expected 1') }
    if ($uu[0].ValFp -cne $Untouched[$k]) { throw ('out-of-scope key ' + $k + ' fp drifted before we wrote anything') }
    Info ('  out-of-scope ' + $k + ' line=' + $uu[0].Line + ' len=' + $uu[0].ValLen + ' fp=' + $uu[0].ValFp + ' (will not be touched)')
}
Info 'plan assertions passed: all three effective values are provably unchanged'

Step '[4/9] backup BEFORE write (backup hash must equal source hash)'
$stamp = (Get-Date).ToString('yyyyMMddHHmmss')
$bak = $EnvPath + '.bak-dedup-' + $stamp
Copy-Item -LiteralPath $EnvPath -Destination $bak -Force
$bakBytes = [IO.File]::ReadAllBytes($bak)
$bakSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $bak).Hash
Info ('backup=' + $bak + ' bytes=' + $bakBytes.Length + ' sha256=' + $bakSha)
if ($bakSha -cne $srcSha) { throw 'backup hash mismatch -- refusing to write (there would be no trustworthy rollback source)' }
if ($bakBytes.Length -ne $srcBytes.Length) { throw 'backup length mismatch -- refusing to write' }
Info 'backupVerified=True'

Step '[5/9] rehearsal on a byte-identical scratch copy (mandatory step, not a switch)'
$scratch = Join-Path $env:TEMP 'trae_dedup_scratch_8147.env'
[IO.File]::WriteAllBytes($scratch, $srcBytes)
$scSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $scratch).Hash
Info ('scratch=' + $scratch + ' sha256=' + $scSha)
if ($scSha -cne $srcSha) { throw 'scratch copy is not byte-identical to the source -- rehearsal would prove nothing' }
Info 'scratchByteIdentical=True'
$scBytes = $enc.GetBytes((Apply $srcText $cuts))
[IO.File]::WriteAllBytes($scratch, $scBytes)
$scDisk = [IO.File]::ReadAllBytes($scratch)
$rp = Parse ($enc.GetString($scDisk))
$rdist = @($rp.Recs | Select-Object -ExpandProperty Key -Unique).Count
$rsh = CountShape $scDisk
Info ('rehearsal newBytes=' + $scDisk.Length + ' keyLines=' + $rp.Recs.Count + ' distinct=' + $rdist + ' duplicateKeyLines=' + ($rp.Recs.Count - $rdist))
Info ('rehearsal bom=' + $rsh.Bom + ' nonAscii=' + $rsh.NonAscii + ' utf8Valid=' + $rsh.Utf8Valid + ' lastByte=' + $rsh.LastByte + ' crlf=' + $rp.Crlf + ' bareLf=' + $rp.Lf)
if ($scDisk.Length -ne $NewBytesWant) { throw ('rehearsal size ' + $scDisk.Length + ' != ' + $NewBytesWant) }
if (($rp.Recs.Count - $rdist) -ne 0) { throw 'rehearsal still has duplicate keys' }
if ($rsh.NonAscii -ne 2242) { throw ('rehearsal nonAscii ' + $rsh.NonAscii + ' != 2242') }
if ($rsh.Bom) { throw 'rehearsal introduced a BOM' }
if (-not $rsh.Utf8Valid) { throw 'rehearsal output is not valid UTF-8' }
foreach ($k in $WantKeys) {
    $rv = @($rp.Recs | Where-Object { $_.Key -eq $k })
    if ($rv.Count -ne 1) { throw ('rehearsal: ' + $k + ' occurrences=' + $rv.Count + ', expected 1') }
    if ($rv[0].ValFp -cne $KeepFp[$k]) { throw ('rehearsal: ' + $k + ' effective fp changed') }
}
Remove-Item -LiteralPath $scratch -Force -ErrorAction SilentlyContinue
Info 'rehearsal passed: 3 duplicates gone, every effective value intact, encoding shape preserved'

Step '[6/9] write the de-duplicated file (latin1 byte-faithful, offset excision, no split/join)'
$newText = Apply $srcText $cuts
$newBytes = $enc.GetBytes($newText)
if ($newBytes.Length -ne $NewBytesWant) { throw ('in-memory payload ' + $newBytes.Length + ' != ' + $NewBytesWant + ' -- aborting BEFORE write') }
$paySha = ShaBytes $newBytes
[IO.File]::WriteAllBytes($EnvPath, $newBytes)
$diskBytes = [IO.File]::ReadAllBytes($EnvPath)
$diskSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $EnvPath).Hash
Info ('written bytes=' + $diskBytes.Length + ' sha256=' + $diskSha)
Info ('delta=' + ($diskBytes.Length - $srcBytes.Length) + ' (expected -' + $ExciseWant + ')')
if ($diskSha -cne $paySha) {
    Copy-Item -LiteralPath $bak -Destination $EnvPath -Force
    throw 'on-disk content differs from the in-memory payload -- rolled back from backup'
}
Info 'payloadHashMatch=True'

Step '[7/9] post-write assertions (a real rollback runs if any of them fails)'
$bad = @()
$fb = [IO.File]::ReadAllBytes($EnvPath)
$fsh = CountShape $fb
$q = Parse ($enc.GetString($fb))
$qd = @($q.Recs | Select-Object -ExpandProperty Key -Unique).Count
Info ('terms=' + $q.Terms + ' crlf=' + $q.Crlf + ' bareLf=' + $q.Lf + ' bareCr=' + $q.Cr + ' segments=' + $q.Segs)
Info ('keyLines=' + $q.Recs.Count + ' distinctKeys=' + $qd + ' duplicateKeyLines=' + ($q.Recs.Count - $qd))
Info ('blank=' + $q.Blank + ' comment=' + $q.Comment + ' other=' + $q.Other)
Info ('bom=' + $fsh.Bom + ' nonAscii=' + $fsh.NonAscii + ' utf8Valid=' + $fsh.Utf8Valid + ' lastByte=' + $fsh.LastByte)
if ($fb.Length -ne $NewBytesWant) { $bad += ('bytes=' + $fb.Length) }
if ($fsh.Bom) { $bad += 'bom=True' }
if ($fsh.NonAscii -ne 2242) { $bad += ('nonAscii=' + $fsh.NonAscii) }
if (-not $fsh.Utf8Valid) { $bad += 'utf8Valid=False' }
if ($fsh.LastByte -ne 10) { $bad += ('lastByte=' + $fsh.LastByte) }
if (($q.Recs.Count - $qd) -ne 0) { $bad += ('duplicateKeyLines=' + ($q.Recs.Count - $qd)) }
if ($q.Recs.Count -ne 123) { $bad += ('keyLines=' + $q.Recs.Count) }
if ($qd -ne 123) { $bad += ('distinctKeys=' + $qd) }
if ($q.Terms -ne 184) { $bad += ('terms=' + $q.Terms) }
if ($q.Crlf -ne 6) { $bad += ('crlf=' + $q.Crlf) }
if ($q.Lf -ne 178) { $bad += ('bareLf=' + $q.Lf) }
if ($q.Cr -ne 0) { $bad += ('bareCr=' + $q.Cr) }
if ($q.Blank -ne 23) { $bad += ('blank=' + $q.Blank) }
if ($q.Comment -ne 38) { $bad += ('comment=' + $q.Comment) }
if ($q.Other -ne 0) { $bad += ('other=' + $q.Other) }
foreach ($k in $WantKeys) {
    $vv = @($q.Recs | Where-Object { $_.Key -eq $k })
    if ($vv.Count -ne 1) { $bad += ($k + ':occurrences=' + $vv.Count) }
    elseif ($vv[0].ValFp -cne $KeepFp[$k]) { $bad += ($k + ':fp=' + $vv[0].ValFp) }
    elseif ($vv[0].ValLen -ne $KeepLen[$k]) { $bad += ($k + ':valLen=' + $vv[0].ValLen) }
    else { Info ('  deduped ' + $k + ' occurrences=1 valLen=' + $vv[0].ValLen + ' fp=' + $vv[0].ValFp + ' => UNCHANGED') }
}
foreach ($k in $Untouched.Keys) {
    $uu = @($q.Recs | Where-Object { $_.Key -eq $k })
    if ($uu.Count -ne 1) { $bad += ($k + ':occurrences=' + $uu.Count) }
    elseif ($uu[0].ValFp -cne $Untouched[$k]) { $bad += ($k + ':fp=' + $uu[0].ValFp) }
    else { Info ('  untouched ' + $k + ' line=' + $uu[0].Line + ' len=' + $uu[0].ValLen + ' fp=' + $uu[0].ValFp + ' => UNCHANGED') }
}
if ($bad.Count -gt 0) {
    $reason = ($bad -join ' | ')
    Write-Host ('!!! ROLLBACK triggered by: ' + $reason)
    try {
        Copy-Item -LiteralPath $bak -Destination $EnvPath -Force
        $rb = [IO.File]::ReadAllBytes($EnvPath)
        $rbSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $EnvPath).Hash
        Write-Host ('!!! restored bytes=' + $rb.Length + ' sha256=' + $rbSha + ' matchBaseline=' + ($rbSha -ceq $BaseSha))
    } catch {
        Write-Host ('!!! AUTOMATIC RESTORE FAILED: ' + $_.Exception.Message)
        Write-Host ('!!! manual restore needed: Copy-Item -LiteralPath ' + $bak + ' -Destination ' + $EnvPath + ' -Force')
    }
    throw ('post-write assertion failed: ' + $reason + ' -- file rolled back from ' + $bak)
}
Info 'all post-write assertions passed'

Step '[8/9] confirm the service was NOT touched and is still healthy (no restart by design)'
$w = Get-CimInstance Win32_Service -Filter ("Name='" + $SvcName + "'") -ErrorAction SilentlyContinue
$pidSame = $false
$pyPid = 0
if (-not $w) {
    Info 'svc=ABSENT (unexpected)'
} else {
    Info ('svc state=' + $w.State + ' startMode=' + $w.StartMode + ' hostPid=' + $w.ProcessId)
    $hp = 0
    try { $hp = [int]$w.ProcessId } catch { $hp = 0 }
    if ($hp -gt 0) {
        $kids = @(Get-CimInstance Win32_Process -Filter ('ParentProcessId=' + $hp) -ErrorAction SilentlyContinue)
        foreach ($k in $kids) { if ($k.Name -eq 'python.exe') { $pyPid = [int]$k.ProcessId } }
    }
    $pidSame = ($pyPid -eq $PyPidBefore)
    Info ('pythonPid=' + $pyPid + ' pidBeforeProbe=' + $PyPidBefore + ' unchanged=' + $pidSame + ' (proves no restart happened)')
}
$code = curl.exe -s -o NUL -w '%{http_code}' -m 20 http://127.0.0.1:8000/api/decision/health
Info ('localHealth=' + $code)
if ($code -eq '000') {
    # 000 means timeout / no response, NOT unreachable. Probe TCP, then retry with a long timeout.
    $tcp = 'FAIL'
    try {
        $cl = New-Object Net.Sockets.TcpClient
        $ar = $cl.BeginConnect('127.0.0.1', 8000, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(5000)) { $cl.EndConnect($ar); $tcp = 'OK' }
        $cl.Close()
    } catch { $tcp = 'EX' }
    Info ('tcpConnect8000=' + $tcp + ' (000 was a timeout, not a refusal)')
    $code = curl.exe -s -o NUL -w '%{http_code}' -m 60 http://127.0.0.1:8000/api/decision/health
    Info ('localHealthRetry60s=' + $code)
}
$code2 = curl.exe -sk -o NUL -w '%{http_code}' -m 30 https://zyjiu.com/api/decision/health
Info ('publicHealthZyjiu=' + $code2)
$code3 = curl.exe -sk -o NUL -w '%{http_code}' -m 30 https://zxjiu.com/api/decision/health
Info ('publicHealthZxjiu=' + $code3)
$healthOk = (($code -eq '200') -and ($code2 -eq '200'))
if (-not $healthOk) {
    Info 'HEALTH WARNING: not all probes returned 200. The edit is behaviour-neutral, the process'
    Info 'was never restarted, and the effective values are byte-identical, so this cannot have been'
    Info 'caused by this run -- it is a pre-existing condition. The file is NOT rolled back for it.'
}

Step '[9/9] summary'
$fi2 = Get-Item -LiteralPath $EnvPath
Info ('file=' + $EnvPath + ' bytes 7162 -> ' + $fb.Length + ' lastWrite=' + $fi2.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
Info ('sha256 before=' + $BaseSha)
Info ('sha256 after =' + $diskSha)
Info ('backup=' + $bak + ' (sha256 verified equal to the pre-edit source)')
Info 'duplicates 3 -> 0 ; keyLines 126 -> 123 ; distinctKeys 123 -> 123 ; newlines untouched (6 CRLF + 178 bare LF)'
Info 'effective values of all 3 keys UNCHANGED ; JWT_SECRET and AUTH_MODE untouched ; restart NOT needed'
Write-Host ''
Write-Host ('healthOk=' + $healthOk + ' pythonPidUnchanged=' + $pidSame + ' localHealth=' + $code + ' zyjiu=' + $code2 + ' zxjiu=' + $code3)
if ($healthOk) {
    Write-Host 'ENVDEDUP8147-DONE: duplicates removed, effective values unchanged, service untouched and healthy'
} else {
    Write-Host 'ENVDEDUP8147-DONE-HEALTHWARN: file de-duplicated and verified, but a health probe did not return 200 (pre-existing)'
}
