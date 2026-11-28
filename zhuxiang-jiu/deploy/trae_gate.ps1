# Local syntax + wire-size gate for helper .ps1 files before sending via cloud assistant.
# Uses Parser::ParseFile (BOM aware). NEVER use PSParser::Tokenize(GetString(bytes)) here:
# that leaves a literal U+FEFF at index 0 and produces a false red on BOM'd scripts.
param(
    [Parameter(Mandatory = $true, Position = 0)][string]$Path
)
$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $Path)) { throw ('missing ' + $Path) }

$bytes = [IO.File]::ReadAllBytes($Path)
$bom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
$nonAscii = 0
foreach ($b in $bytes) { if ($b -gt 127) { $nonAscii++ } }

Write-Host ('path=' + $Path)
Write-Host ('bytes=' + $bytes.Length + ' bom=' + $bom + ' nonAscii=' + $nonAscii)
if (($nonAscii -gt 0) -and (-not $bom)) {
    Write-Host '  WARN non-ascii content without BOM: PS 5.1 will decode as GBK'
}

$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
Write-Host ('parseErrors=' + @($errors).Count)
foreach ($e in @($errors)) {
    Write-Host ('  ERR line=' + $e.Extent.StartLineNumber + ' col=' + $e.Extent.StartColumnNumber + ' ' + $e.Message)
}

# Same computation the Send path performs: ReadAllText (BOM consumed) -> UTF8 -> base64.
$body = [IO.File]::ReadAllText($Path)
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body))
Write-Host ('chars=' + $body.Length + ' b64WireLen=' + $b64.Length + ' cap=24576 fits=' + ($b64.Length -le 24576))

# Credential literal scan: helper scripts must never carry secrets.
$leaks = @()
foreach ($pat in @('LTAI[0-9A-Za-z]{12,}', '(?i)(accesskeysecret|access_key_secret)\s*[=:]\s*[0-9A-Za-z]{20,}')) {
    foreach ($m in [regex]::Matches($body, $pat)) { $leaks += ($m.Index.ToString() + ':' + $m.Length) }
}
Write-Host ('credLiteralHits=' + $leaks.Count + $(if ($leaks.Count -gt 0) { ' at ' + ($leaks -join ',') } else { '' }))

Write-Host 'GATE-DONE'
