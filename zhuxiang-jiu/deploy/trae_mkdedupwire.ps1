# Generator for a gzip+base64 wire wrapper.
#
# Why: the cloud assistant CommandContent cap is 24576 base64 chars, i.e. 18432 raw ASCII
# bytes (floor(24576/4)*3). trae_envdedup8147.ps1 is 21515 bytes => b64 28688 => fits=False.
# Trimming it would destroy the evidence trail and every throw message in a script that
# WRITES A PRODUCTION FILE, so instead the script is shipped compressed and byte-exact.
#
# The inner script is NOT modified in any way. The wrapper decompresses it, verifies
# sha256 AND length in memory, verifies sha256 AGAIN after writing to disk, and only then
# runs it. Any mismatch throws before a single line of the inner script executes.
#
# Note on the template: it deliberately contains NO nested here-string. A line starting
# with '@ would terminate the outer here-string early, so the base64 blob is emitted as
# chunked single-quoted strings (base64 alphabet has no quote, no $ and no backtick).
param(
    [Parameter(Mandatory = $true, Position = 0)][string]$Src,
    [Parameter(Mandatory = $true, Position = 1)][string]$Out
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Hex([byte[]]$b) {
    return (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))) -replace '-', '')
}

if (-not (Test-Path -LiteralPath $Src)) { throw ('missing ' + $Src) }
$bytes = [IO.File]::ReadAllBytes($Src)
$innerSha = Hex $bytes
$innerName = [IO.Path]::GetFileName($Src)

$na = 0
foreach ($b in $bytes) { if ($b -gt 127) { $na++ } }
$bom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
Write-Host ('inner name=' + $innerName + ' bytes=' + $bytes.Length + ' bom=' + $bom + ' nonAscii=' + $na)
Write-Host ('inner sha256=' + $innerSha)
if ($na -ne 0) {
    # a BOM'd non-ascii inner script would need WriteAllBytes + an explicit BOM strip decision;
    # refuse rather than silently ship something whose encoding we did not reason about.
    throw ('inner script has ' + $na + ' non-ascii bytes -- this generator only handles pure ASCII payloads')
}

$msC = New-Object IO.MemoryStream
$gz = New-Object IO.Compression.GZipStream($msC, [IO.Compression.CompressionLevel]::Optimal, $true)
$gz.Write($bytes, 0, $bytes.Length)
$gz.Close()
$comp = $msC.ToArray()
$msC.Close()
$b64 = [Convert]::ToBase64String($comp)
Write-Host ('gzip bytes=' + $comp.Length + ' b64 chars=' + $b64.Length + ' ratio=' + [math]::Round($comp.Length / $bytes.Length, 3))

# round-trip the compression HERE, before generating anything: the generator must not emit a
# wrapper it has not itself proved decodes back to the exact source bytes.
$msIn = New-Object IO.MemoryStream(, [Convert]::FromBase64String($b64))
$ds = New-Object IO.Compression.GZipStream($msIn, [IO.Compression.CompressionMode]::Decompress)
$msR = New-Object IO.MemoryStream
$ds.CopyTo($msR)
$ds.Close(); $msIn.Close()
$back = $msR.ToArray()
$msR.Close()
if ($back.Length -ne $bytes.Length) { throw ('generator self-test: length ' + $back.Length + ' != ' + $bytes.Length) }
if ((Hex $back) -cne $innerSha) { throw 'generator self-test: gzip round-trip is not byte-exact' }
Write-Host 'generatorSelfTest=OK (gzip round-trip byte-exact)'

# ---- chunked single-quoted assignments for the blob ----
# Chunk size 8000. Every chunk costs 12 bytes of PS syntax ('$B64 += ''' + payload + CRLF) and the
# whole wrapper has to fit in 18432 raw ASCII bytes, so this number is a size lever, not a style
# choice. MEASURED: a 16416-char payload is 9 chunks / 108 wasted bytes at 2000 -> wrapper 18445 /
# b64WireLen 24596, OVER the 24576 cap by 20 chars; 3 chunks / 36 bytes at 8000 fits. At 200 it was
# ~1000 wasted. Never lower this without re-reading the fits= line the generator prints.
# The size variable is $ChunkSize, NOT $Chunk. PowerShell variable names are case-insensitive, so
# $Chunk and the per-iteration payload string $chunk below were ONE variable: the first iteration
# overwrote it with base64, then `$i += $Chunk` tried to add that string to an Int32 and threw
# InvalidCastFromStringToInteger. Scan the scope for name collisions before adding one.
$ChunkSize = 8000
$sb = New-Object Text.StringBuilder
[void]$sb.AppendLine('$B64 = ''''')
for ($i = 0; $i -lt $b64.Length; $i += $ChunkSize) {
    $chunk = $b64.Substring($i, [Math]::Min($ChunkSize, $b64.Length - $i))
    [void]$sb.AppendLine('$B64 += ''' + $chunk + '''')
}
$blobBlock = $sb.ToString().TrimEnd("`r", "`n")

$tpl = @'
# AUTO-GENERATED wire wrapper -- regenerate with trae_mkdedupwire.ps1, do not edit.
# inner __INNER_NAME__ bytes __INNER_LEN__ sha256 __INNER_SHA__
# gzipped: inner exceeds the 18432-byte cap. Rebuilt byte-exactly, sha256+length verified twice.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$InnerName = '__INNER_NAME__'
$InnerLen  = __INNER_LEN__
$InnerSha  = '__INNER_SHA__'

__BLOB__

function Hex([byte[]]$b) {
    return (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))) -replace '-', '')
}

Write-Host ('wrapper innerName=' + $InnerName + ' innerLen=' + $InnerLen + ' b64chars=' + $B64.Length)
$cmp = [Convert]::FromBase64String($B64)
$msIn = New-Object IO.MemoryStream(,$cmp)
$ds = New-Object IO.Compression.GZipStream($msIn, [IO.Compression.CompressionMode]::Decompress)
$msOut = New-Object IO.MemoryStream
$ds.CopyTo($msOut)
$ds.Close()
$msIn.Close()
$payload = $msOut.ToArray()
$msOut.Close()

$sha = Hex $payload
Write-Host ('unpacked bytes=' + $payload.Length + ' sha256=' + $sha)
if ($payload.Length -ne $InnerLen) { throw ('decompressed length ' + $payload.Length + ' != ' + $InnerLen + ' -- refusing to run anything') }
if ($sha -cne $InnerSha) { throw 'decompressed sha256 mismatch -- refusing to run anything' }
Write-Host 'unpackVerified=True'

$innerPath = Join-Path $env:TEMP $InnerName
[IO.File]::WriteAllBytes($innerPath, $payload)
$disk = [IO.File]::ReadAllBytes($innerPath)
$sha2 = Hex $disk
Write-Host ('inner=' + $innerPath + ' bytes=' + $disk.Length + ' sha256=' + $sha2)
if ($sha2 -cne $InnerSha) { throw ('on-disk sha256 mismatch at ' + $innerPath + ' -- refusing to run') }
Write-Host 'diskVerified=True'

& $innerPath
Write-Host ('innerExitCode=' + $LASTEXITCODE)
Write-Host 'WIRE-DONE'
'@

$w = $tpl.Replace('__INNER_NAME__', $innerName).Replace('__INNER_LEN__', [string]$bytes.Length).Replace('__INNER_SHA__', $innerSha).Replace('__BLOB__', $blobBlock)

# pure ASCII + CRLF, no BOM (the payload is ASCII, so PS 5.1 GBK decoding is a non-issue)
$w = $w -replace "`r`n", "`n"
$w = $w -replace "`n", "`r`n"
# UTF8, not ASCII: ASCII.GetBytes silently maps every non-ascii char to '?', which would make
# the guard below a false green. UTF8.GetBytes preserves >127 as real bytes so it can be caught.
$wBytes = [Text.Encoding]::UTF8.GetBytes($w)
foreach ($x in $wBytes) { if ($x -gt 127) { throw 'wrapper is not pure ASCII -- aborting' } }
[IO.File]::WriteAllBytes($Out, $wBytes)

$rd = [IO.File]::ReadAllBytes($Out)
Write-Host ('wrapper path=' + $Out)
Write-Host ('wrapper bytes=' + $rd.Length + ' sha256=' + (Hex $rd))

$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Out, [ref]$tokens, [ref]$errors)
Write-Host ('wrapper parseErrors=' + @($errors).Count)
foreach ($e in @($errors)) {
    Write-Host ('  ERR line=' + $e.Extent.StartLineNumber + ' col=' + $e.Extent.StartColumnNumber + ' ' + $e.Message)
}
if (@($errors).Count -ne 0) { throw 'generated wrapper does not parse' }

$body = [IO.File]::ReadAllText($Out)
$wire = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body))
Write-Host ('wrapper chars=' + $body.Length + ' b64WireLen=' + $wire.Length + ' cap=24576 fits=' + ($wire.Length -le 24576))
if ($wire.Length -gt 24576) { throw 'wrapper still exceeds the wire cap' }

Write-Host 'MKWIRE-DONE'
