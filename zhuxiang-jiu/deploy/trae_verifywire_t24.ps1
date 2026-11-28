# Three-check verification of the t24 wire wrapper BEFORE it is sent to production.
#   [1/3] independent unpack: re-extract the blob from the wrapper and compare against the
#         inner script on disk. td12d was burned by a stale blob (wrapper built from an older
#         inner), so "we just generated it" is not accepted as proof.
#   [2/3] wrapper gate: ASCII purity / BOM / CRLF / parse errors / sentinel / wire cap /
#         mutating-verb scan (the wrapper may write its own TEMP copy, nothing else).
#   [3/3] local dry run on THIS PC: catches runtime errors (undefined variables, wrong .NET
#         API usage, cmdlet absence) that a parse-only gate cannot see. The probe is
#         read-only, so running it here is safe. Output is captured to a file and only the
#         diagnostics are echoed, to keep this report short.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$W = 'C:\Users\ccvcc\AppData\Local\Temp\trae_svcprobewire39107.ps1'
$I = 'C:\Users\ccvcc\AppData\Local\Temp\trae_svcprobe39107.ps1'
$LOG = 'C:\Users\ccvcc\AppData\Local\Temp\t24_dryrun.log'

function Hex([byte[]]$b) {
    return (([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))) -replace '-', '')
}

$wBody = [IO.File]::ReadAllText($W)
$iBytes = [IO.File]::ReadAllBytes($I)
$iSha = Hex $iBytes

# ---- [1/3] independent unpack ----
Write-Output '=== [1/3] INDEPENDENT UNPACK ==='
$m = [regex]::Matches($wBody, "(?m)^\`$B64 \+= '([A-Za-z0-9+/=]+)'\s*$")
$blob = -join ($m | ForEach-Object { $_.Groups[1].Value })
Write-Output ('  blobAssignments=' + $m.Count + ' blobChars=' + $blob.Length)
$msIn = New-Object IO.MemoryStream(, [Convert]::FromBase64String($blob))
$ds = New-Object IO.Compression.GZipStream($msIn, [IO.Compression.CompressionMode]::Decompress)
$msR = New-Object IO.MemoryStream
$ds.CopyTo($msR); $ds.Close(); $msIn.Close()
$back = $msR.ToArray(); $msR.Close()
$bSha = Hex $back
Write-Output ('  unpackedBytes=' + $back.Length + ' unpackedSha256=' + $bSha)
Write-Output ('  diskInnerBytes=' + $iBytes.Length + ' diskInnerSha256=' + $iSha)
$stale = ($bSha -cne $iSha -or $back.Length -ne $iBytes.Length)
Write-Output ('  staleWrapper=' + $stale)
Write-Output ('  headerClaimShaMatchesDisk=' + ($wBody -match [regex]::Escape($iSha)))
if ($stale) { Write-Output 'VERDICT-UNPACK FAIL'; exit 1 }
Write-Output '  VERDICT-UNPACK PASS: BLOB-EQUALS-DISK-INNER'

# ---- [2/3] wrapper gate ----
Write-Output ''
Write-Output '=== [2/3] WRAPPER GATE ==='
$wBytes = [IO.File]::ReadAllBytes($W)
$nonAscii = @($wBytes | Where-Object { $_ -gt 127 })
$bom = ($wBytes.Length -ge 3 -and $wBytes[0] -eq 0xEF -and $wBytes[1] -eq 0xBB -and $wBytes[2] -eq 0xBF)
$crlf = ([regex]::Matches($wBody, "`r`n")).Count
$errs = $null; $toks = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($W, [ref]$toks, [ref]$errs)
$perr = if ($errs) { @($errs).Count } else { 0 }
$b64Len = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($wBody)).Length
$fits = ($b64Len -le 24576)
$sentWire = ([regex]::Matches($wBody, 'WIRE-DONE')).Count
$mutRe = '(?i)\b(Start-Service|Stop-Service|Restart-Service|Restart-Computer|Stop-Computer|Set-Service|New-Service|Remove-Service|taskkill|Stop-Process|Start-Process|Set-ItemProperty|Remove-ItemProperty|Set-Content|Add-Content|Out-File|Remove-Item\s|Set-ScheduledTask|Register-ScheduledTask|Unregister-ScheduledTask|Set-NetFirewall|New-NetFirewall|Remove-NetFirewall|netsh\s+advfirewall|nginx\.exe\s+-s)'
$mut = @([regex]::Matches($wBody, $mutRe))
Write-Output ('  wrapperBytes=' + $wBytes.Length + ' wrapperSha256=' + (Hex $wBytes))
Write-Output ('  nonAscii=' + $nonAscii.Count + ' bom=' + $bom + ' crlfPairs=' + $crlf + ' lines=' + (($wBody -split "`n").Count))
Write-Output ('  parseErrors=' + $perr + ' sentinelWireDone=' + $sentWire + ' mutatingVerbScan=' + $mut.Count)
Write-Output ('  b64WireLen=' + $b64Len + ' cap=24576 fits=' + $fits)
foreach ($e in @($errs) | Select-Object -First 6) { Write-Output ('  PARSE L' + $e.Extent.StartLineNumber + ': ' + $e.Message) }
$gate = ($nonAscii.Count -eq 0 -and -not $bom -and $perr -eq 0 -and $fits -and $sentWire -ge 1 -and $mut.Count -eq 0)
Write-Output ('  VERDICT-WRAPPERGATE ' + $(if ($gate) { 'PASS' } else { 'FAIL' }))
if (-not $gate) { exit 1 }

# ---- [3/3] local dry run ----
Write-Output ''
Write-Output '=== [3/3] LOCAL DRY RUN (this PC, read-only) ==='
if (Test-Path -LiteralPath $LOG) { Remove-Item -LiteralPath $LOG -Force }
$sw = [Diagnostics.Stopwatch]::StartNew()
$p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $W) `
    -NoNewWindow -Wait -PassThru -RedirectStandardOutput $LOG
$sw.Stop()
Write-Output ('  dryRunExitCode=' + $p.ExitCode + ' elapsedMs=' + $sw.ElapsedMilliseconds)
$txt = ''
if (Test-Path -LiteralPath $LOG) { $txt = [IO.File]::ReadAllText($LOG) }
$dl = ($txt -split "`n")
Write-Output ('  dryRunOutputLines=' + $dl.Count + ' outputBytes=' + $txt.Length)
Write-Output ('  reachedSvcprobeDone=' + ($txt -match '=== SVCPROBE-DONE ==='))
Write-Output ('  reachedWireDone=' + ($txt -match 'WIRE-DONE'))
Write-Output ('  unpackVerified=' + ($txt -match 'unpackVerified=True') + ' diskVerified=' + ($txt -match 'diskVerified=True'))
# runtime-error sweep: parse-clean scripts still die on undefined vars, missing cmdlets, .NET misuse
$errRe = '(?i)(Exception|ErrorRecord|not recognized|无法将|术语|ItemNotFound|MethodNotFound|PropertyNotFound|InvalidOperation|NullReference|IndexOutOfRange|InvalidCast|MissingMethod|TypeNotFound|does not exist|Cannot find)'
$hits = @()
for ($k = 0; $k -lt $dl.Count; $k++) {
    if ($dl[$k] -match $errRe) { $hits += ('  L' + ($k + 1) + ': ' + $dl[$k].TrimEnd()) }
}
Write-Output ('  runtimeErrorLines=' + $hits.Count)
foreach ($h in ($hits | Select-Object -First 25)) { Write-Output $h }
Write-Output '  --- VERDICT line(s) from the dry run ---'
foreach ($l in $dl) { if ($l -match 'VERDICT|innerExitCode|WIRE-DONE') { Write-Output ('  ' + $l.TrimEnd()) } }
Write-Output ''
Write-Output ('  fullLog=' + $LOG)
Write-Output '=== VERIFY3-DONE ==='
