# [证书真修复] 新证书部署到 nginx 实际读取的 conf 目录 + 重启 + 双向验证
$ErrorActionPreference = 'Continue'
# 备份 conf 目录旧证书
Copy-Item C:\nginx\conf\cert.pem C:\nginx\conf\cert.pem.bak-20261021 -Force
Copy-Item C:\nginx\conf\key.pem C:\nginx\conf\key.pem.bak-20261021 -Force
# 新证书写入 conf 目录(nginx 相对路径实际解析位置)
Copy-Item C:\Certbot\live\zyjiu.com\fullchain.pem C:\nginx\conf\cert.pem -Force
Copy-Item C:\Certbot\live\zyjiu.com\privkey.pem C:\nginx\conf\key.pem -Force
Write-Host ('conf\cert.pem new size=' + (Get-Item C:\nginx\conf\cert.pem).Length)
# 重启
Stop-Process -Name nginx -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 3
if ((Get-Service nginx8147).Status -ne 'Running') { Start-Service nginx8147; Start-Sleep -Seconds 5 }
Write-Host ('procs=' + (Get-Process nginx -ErrorAction SilentlyContinue).Count)
Start-Sleep -Seconds 3
foreach ($target in @('127.0.0.1', '8.147.66.237')) {
    try {
        $tcp = New-Object Net.Sockets.TcpClient($target, 443)
        $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, { param($a,$b,$c,$d) $true })
        $ssl.AuthenticateAsClient('www.zyjiu.com')
        $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
        Write-Host ('SNI=www@' + $target + ' notAfter=' + $cert.NotAfter.ToUniversalTime().ToString('yyyy-MM-dd HH:mm') + ' UTC thumb=' + $cert.Thumbprint.Substring(0,8))
        $ssl.Dispose(); $tcp.Dispose()
    } catch { Write-Host ($target + ' ERR: ' + $_.Exception.Message.Substring(0, 90)) }
}
Write-Host 'CERTFIX-DONE'