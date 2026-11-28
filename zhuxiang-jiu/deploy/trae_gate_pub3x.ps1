$ErrorActionPreference = 'Stop'
$T = 'C:\Users\ccvcc\AppData\Local\Temp\trae_pub3x8147.ps1'
$bytes = [IO.File]::ReadAllBytes($T)
$nonAscii = @($bytes | Where-Object { $_ -gt 127 })
$body = [IO.File]::ReadAllText($T)
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body))
$errs = $null
$toks = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($T, [ref]$toks, [ref]$errs)
Write-Output ('bytes=' + $bytes.Length)
Write-Output ('chars=' + $body.Length)
Write-Output ('lines=' + ($body.Split("`n")).Count)
Write-Output ('nonAscii=' + $nonAscii.Count)
Write-Output ('bom=' + ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF))
Write-Output ('crlfPairs=' + ([regex]::Matches($body, "`r`n")).Count)
Write-Output ('parseErrors=' + $(if ($errs) { $errs.Count } else { 0 }))
Write-Output ('b64WireLen=' + $b64.Length + ' fits=' + ($b64.Length -le 24576))
Write-Output ('sentinelCount=' + ([regex]::Matches($body, [regex]::Escape('PUB3X-DONE'))).Count)
Write-Output ('hardcodedSecretScan=' + ([regex]::Matches($body, '(?i)(password|passwd|secret|token)\s*[:=]\s*[''"][^''"]{4,}')).Count)
Write-Output '=== GATE-DONE ==='
