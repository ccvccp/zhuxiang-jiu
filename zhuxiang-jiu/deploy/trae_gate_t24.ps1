# Gate for the t24 read-only service probe (39.107.43.149 / zxjiu.com). READ-ONLY over
# the target file. Unlike the t25 gate this one MUST also measure the wire size, because
# the probe is delivered through Aliyun RunCommand, whose CommandContent base64 cap is
# 24576 (aliyun-ecs-rpc.ps1 throws past it). Checks: ASCII purity, BOM, CRLF pairs,
# PowerShell parse errors, sentinel presence, hardcoded-secret scan, bare-phone scan,
# base64(UTF-8) wire length vs 24576.
$ErrorActionPreference = 'Stop'

$T = 'C:\Users\ccvcc\AppData\Local\Temp\trae_svcprobe39107.ps1'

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

$sentinel = '=== SVCPROBE-DONE ==='
$sentinelCount = ([regex]::Matches($body, [regex]::Escape($sentinel))).Count

# wire size: exactly what aliyun-ecs-rpc.ps1 'Send' computes, base64(UTF-8). Not UTF-16LE:
# two historical attempts blew CmdContent.ExceedLimit that way.
$b64Len = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body)).Length
$b64Limit = 24576
$fits = ($b64Len -le $b64Limit)

# secret scan: assignment-ish forms of credential keywords followed by a quoted literal
$secretRe = '(?i)(api[_-]?key|apikey|secret|password|passwd|pwd|token|private[_-]?key|access[_-]?key)\s*[:=]\s*[''"][^''"]{4,}[''"]'
$secretHits = @([regex]::Matches($body, $secretRe))
$secretLineNos = @($secretHits | ForEach-Object {
    $idx = $body.Substring(0, $_.Index)
    ($idx -split "`n").Count
})

# bare 11-digit phone-looking literal scan (should be zero: assemble from code points)
$phoneRe = '(?<!\d)1[3-9]\d{9}(?!\d)'
$phoneHits = @([regex]::Matches($body, $phoneRe))
$phoneLineNos = @($phoneHits | ForEach-Object {
    $idx = $body.Substring(0, $_.Index)
    ($idx -split "`n").Count
})

# read-only self-attestation: the authorization says "produce a qualification, then the
# user decides whether to restart", so a mutating verb on a service/process/file/registry
# key would exceed the grant even if the rest of the script is clean.
$mutRe = '(?i)\b(Start-Service|Stop-Service|Restart-Service|Restart-Computer|Stop-Computer|Set-Service|New-Service|Remove-Service|sc\.exe\s+(start|stop|delete|config)|net\s+stop|net\s+start|nginx\.exe\s+-s|taskkill|Stop-Process|Kill\s*\(|Start-Process|Set-ItemProperty|Remove-ItemProperty|New-ItemProperty|Set-Item\s|Remove-Item\s|Set-Content|Add-Content|Out-File|New-Item\s|Set-ScheduledTask|Register-ScheduledTask|Unregister-ScheduledTask|Set-NetFirewall|New-NetFirewall|Remove-NetFirewall|netsh\s+advfirewall)'
$mutHits = @([regex]::Matches($body, $mutRe))
$mutLineNos = @($mutHits | ForEach-Object {
    $idx = $body.Substring(0, $_.Index)
    ($idx -split "`n").Count
})

Write-Output '=== GATE t24 svcprobe39107 ==='
Write-Output ('file=' + $T)
Write-Output ('bytes=' + $bytes.Length + ' chars=' + $body.Length + ' lines=' + $lines.Count)
Write-Output ('nonAscii=' + $nonAscii.Count)
Write-Output ('bom=' + $bom)
Write-Output ('crlfPairs=' + $crlfPairs)
Write-Output ('parseErrors=' + $parseErrors)
Write-Output ('sentinelCount=' + $sentinelCount + ' (expect 3: unchanged-FAIL, INCONCLUSIVE-FAIL, PASS)')
Write-Output ('b64WireLen=' + $b64Len + ' limit=' + $b64Limit + ' fits=' + $fits + $(if (-not $fits) { ' -> OVER LIMIT, needs the gzip+base64 wrapper (td3 pattern)' } else { '' }))
Write-Output ('hardcodedSecretScan=' + $secretHits.Count + $(if ($secretHits.Count) { ' atLines=' + ($secretLineNos -join ',') } else { '' }))
Write-Output ('barePhoneLiteralScan=' + $phoneHits.Count + $(if ($phoneHits.Count) { ' atLines=' + ($phoneLineNos -join ',') } else { '' }))
Write-Output ('mutatingVerbScan=' + $mutHits.Count + $(if ($mutHits.Count) { ' atLines=' + ($mutLineNos -join ',') } else { '' }))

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
if ($mutHits.Count -gt 0) {
    $shown = 0
    for ($i = 0; $i -lt $lines.Count -and $shown -lt 8; $i++) {
        $m = @([regex]::Matches($lines[$i], $mutRe))
        if ($m.Count -gt 0) {
            Write-Output ('  MUTATING L' + ($i + 1) + ': ' + (($m | ForEach-Object { $_.Value }) -join ',') + ' | ' + $lines[$i].Trim())
            $shown++
        }
    }
}

$gate = ($nonAscii.Count -eq 0 -and -not $bom -and $crlfPairs -eq 0 -and $parseErrors -eq 0 -and $sentinelCount -ge 3 -and $fits -and $secretHits.Count -eq 0 -and $phoneHits.Count -eq 0 -and $mutHits.Count -eq 0)
Write-Output ''
if ($gate) {
    Write-Output 'VERDICT-GATE PASS'
} else {
    Write-Output 'VERDICT-GATE FAIL'
}
Write-Output '=== GATE-DONE ==='
if ($gate) { exit 0 } else { exit 1 }
