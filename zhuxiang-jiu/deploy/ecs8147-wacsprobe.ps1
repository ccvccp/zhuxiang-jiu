param()
# 探测 win-acme(wacs) + 现有证书目录 + 443 证书实际内容(改用 powershell 取证书)
$c1 = Get-ChildItem C:\ -Recurse -Filter 'wacs.exe' -ErrorAction SilentlyContinue | Select-Object -First 3 -ExpandProperty FullName
Write-Host ("wacs.exe: " + ($c1 -join ' ; '))
$ssl = Get-ChildItem 'C:\nginx\ssl' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name
Write-Host ("nginx-ssl-dir: " + ($ssl -join ' , '))
# 443 实际证书(powershell TcpClient SslStream)
try {
  $tcp = New-Object Net.Sockets.TcpClient('127.0.0.1', 443)
  $sslstream = New-Object Net.Security.SslStream($tcp.GetStream(), $false, { $true })
  $sslstream.AuthenticateAsClient('zyjiu.com')
  $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($sslstream.RemoteCertificate)
  Write-Host ("cert443-subject: " + $cert.Subject)
  Write-Host ("cert443-issuer: " + $cert.Issuer)
  Write-Host ("cert443-expire: " + $cert.NotAfter)
  $sslstream.Dispose(); $tcp.Dispose()
} catch { Write-Host ("cert-check-fail: " + $_.Exception.Message) }
# nginx conf 443 段证书路径
Select-String -Path C:\nginx\conf\nginx.conf -Pattern 'ssl_certificate' | ForEach-Object { Write-Host ("conf: " + $_.Line.Trim()) }
Write-Host 'WACS-PROBE-DONE'
