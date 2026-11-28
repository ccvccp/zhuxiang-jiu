# [win-acme 安装] 下载 wacs.exe(证书申请工具, 双域名 SAN 修复用)
$ErrorActionPreference = 'Continue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
New-Item -ItemType Directory -Path C:\wacs -Force | Out-Null
if (Test-Path C:\wacs\wacs.exe) { Write-Host 'WACS-EXISTS'; exit 0 }
$urls = @(
  'https://github.com/win-acme/win-acme/releases/download/v2.2.0.1771/winacme.v2.2.0.1771.x64.pluggable.zip',
  'https://ghproxy.net/https://github.com/win-acme/win-acme/releases/download/v2.2.0.1771/winacme.v2.2.0.1771.x64.pluggable.zip'
)
$ok = $false
foreach ($u in $urls) {
    try {
        Write-Host ('try: ' + $u.Substring(0, 60))
        Invoke-WebRequest $u -OutFile C:\wacs\wacs.zip -UseBasicParsing -TimeoutSec 300
        if ((Get-Item C:\wacs\wacs.zip).Length -gt 100000) { $ok = $true; break }
    } catch { Write-Host ('fail: ' + $_.Exception.Message.Substring(0, 80)) }
}
if (-not $ok) { Write-Host 'DOWNLOAD-FAIL'; exit 1 }
Expand-Archive C:\wacs\wacs.zip -DestinationPath C:\wacs -Force
Write-Host ('wacs=' + (Test-Path C:\wacs\wacs.exe))
& C:\wacs\wacs.exe --version 2>&1 | Select-Object -First 3 | ForEach-Object { Write-Host $_ }
Write-Host 'WACS-INSTALL-DONE'