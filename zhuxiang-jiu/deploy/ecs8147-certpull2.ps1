# [证书导出] fullchain 段2(2400 之后) + privkey 全量
$ErrorActionPreference = 'Continue'
$pem = [IO.File]::ReadAllText('C:\Certbot\live\zyjiu.com\fullchain.pem')
$b = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pem))
$rest = if ($b.Length -gt 2400) { $b.Substring(2400) } else { '' }
for ($i = 0; $i -lt $rest.Length; $i += 200) {
    Write-Host ('C2:' + $rest.Substring($i, [Math]::Min(200, $rest.Length - $i)))
}
$key = [IO.File]::ReadAllText('C:\Certbot\live\zyjiu.com\privkey.pem')
$kb = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($key))
for ($i = 0; $i -lt $kb.Length; $i += 200) {
    Write-Host ('K1:' + $kb.Substring($i, [Math]::Min(200, $kb.Length - $i)))
}
Write-Host 'CERTPULL2-DONE'