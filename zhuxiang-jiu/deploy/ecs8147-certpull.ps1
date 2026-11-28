# [证书导出] 分段输出新证书 b64(fullchain 段1: 前 2400 字符)
$ErrorActionPreference = 'Continue'
$pem = [IO.File]::ReadAllText('C:\Certbot\live\zyjiu.com\fullchain.pem')
$b = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pem))
Write-Host ('TLEN=' + $b.Length)
$seg = $b.Substring(0, [Math]::Min(2400, $b.Length))
for ($i = 0; $i -lt $seg.Length; $i += 200) {
    Write-Host ('C1:' + $seg.Substring($i, [Math]::Min(200, $seg.Length - $i)))
}
Write-Host 'CERTPULL1-DONE'