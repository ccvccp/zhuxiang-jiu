# Gate for the t25 public re-verification script. READ-ONLY over the target file.
# Checks: ASCII purity, BOM, CRLF pairs, PowerShell parse errors, sentinel presence,
# and a hardcoded-secret scan (security-hard-coded.md forbid #2).
$ErrorActionPreference = 'Stop'

$T = 'C:\Users\ccvcc\AppData\Local\Temp\trae_t25verify.ps1'

if (-not (Test-Path -LiteralPath $T)) { Write-Output ('MISSING: ' + $T); exit 1 }

$bytes = [IO.File]::ReadAllBytes($T)
$body  = [IO.File]::ReadAllText($T)
$lines = ($body -split "`n")

$nonAscii = @($bytes | Where-Object { $_ -gt 127 })
$bom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
$crlfPairs = ([regex]::Matches($body, "`r`n")).Count

$errs = $null
$toks = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($T, [ref]$toks, [ref]$errs)
$parseErrors = if ($errs) { @($errs).Count } else { 0 }

$sentinel = '=== T25-DONE ==='
$sentinelCount = ([regex]::Matches($body, [regex]::Escape($sentinel))).Count

# secret scan: assignment-ish forms of credential keywords followed by a quoted literal
$secretRe = '(?i)(api[_-]?key|apikey|secret|password|passwd|pwd|token|private[_-]?key|access[_-]?key)\s*[:=]\s*[''"][^''"]{4,}[''"]'
$secretHits = @([regex]::Matches($body, $secretRe))
$secretLineNos = @($secretHits | ForEach-Object {
    $idx = $body.Substring(0, $_.Index)
    ($idx -split "`n").Count
})

# bare 11-digit phone-looking literal scan (should be zero: it must be code-point assembled)
$phoneRe = '(?<!\d)1[3-9]\d{9}(?!\d)'
$phoneHits = @([regex]::Matches($body, $phoneRe))
$phoneLineNos = @($phoneHits | ForEach-Object {
    $idx = $body.Substring(0, $_.Index)
    ($idx -split "`n").Count
})

Write-Output ('=== GATE t25verify ===')
Write-Output ('file=' + $T)
Write-Output ('bytes=' + $bytes.Length + ' chars=' + $body.Length + ' lines=' + $lines.Count)
Write-Output ('nonAscii=' + $nonAscii.Count)
Write-Output ('bom=' + $bom)
Write-Output ('crlfPairs=' + $crlfPairs)
Write-Output ('parseErrors=' + $parseErrors)
Write-Output ('sentinelCount=' + $sentinelCount + ' (expect >=2: pass and fail branches)')
Write-Output ('hardcodedSecretScan=' + $secretHits.Count + $(if ($secretHits.Count) { ' atLines=' + ($secretLineNos -join ',') } else { '' }))
Write-Output ('barePhoneLiteralScan=' + $phoneHits.Count + $(if ($phoneHits.Count) { ' atLines=' + ($phoneLineNos -join ',') } else { '' }))

if ($parseErrors -gt 0) {
    foreach ($e in @($errs) | Select-Object -First 8) {
        Write-Output ('  PARSE L' + $e.Extent.StartLineNumber + ': ' + $e.Message)
    }
}
if ($nonAscii.Count -gt 0) {
    $shown = 0
    for ($i = 0; $i -lt $lines.Count -and $shown -lt 8; $i++) {
        $bad = @([Text.Encoding]::UTF8.GetBytes($lines[$i]) | Where-Object { $_ -gt 127 })
        if ($bad.Count -gt 0) {
            Write-Output ('  NONASCII L' + ($i + 1) + ' count=' + $bad.Count)
            $shown++
        }
    }
}

$gate = ($nonAscii.Count -eq 0 -and -not $bom -and $crlfPairs -eq 0 -and $parseErrors -eq 0 -and $sentinelCount -ge 2 -and $secretHits.Count -eq 0 -and $phoneHits.Count -eq 0)
Write-Output ''
if ($gate) {
    Write-Output 'VERDICT-GATE PASS'
} else {
    Write-Output 'VERDICT-GATE FAIL'
}
Write-Output '=== GATE-DONE ==='
if ($gate) { exit 0 } else { exit 1 }
