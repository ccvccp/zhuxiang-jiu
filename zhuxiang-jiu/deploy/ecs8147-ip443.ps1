# [公网真路径测试] ECS 显式连 8.147.66.237:443 + 全 nginx 进程/监听排查 + 出网公网 IP
$ErrorActionPreference = 'Continue'
Write-Host '===== 显式公网 IP 443 SNI 测试 ====='
foreach ($sni in @('zyjiu.com', 'www.zyjiu.com')) {
    try {
        $tcp = New-Object Net.Sockets.TcpClient('8.147.66.237', 443)
        $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, { param($a,$b,$c,$d) $true })
        $ssl.AuthenticateAsClient($sni)
        $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
        Write-Host ('IP443 ' + $sni + ' subject=' + $cert.Subject + ' notAfter=' + $cert.NotAfter.ToString('yyyy-MM-dd HH:mm'))
        $ssl.Dispose(); $tcp.Dispose()
    } catch { Write-Host ('IP443 ' + $sni + ' ERR: ' + $_.Exception.Message.Substring(0, [Math]::Min(100, $_.Exception.Message.Length))) }
}
Write-Host '===== ECS 出网公网 IP ====='
try { $pub = (Invoke-WebRequest -Uri 'https://api.ipify.org' -UseBasicParsing -TimeoutSec 10).Content; Write-Host ('egress_ip=' + $pub) } catch { Write-Host ('egress_err: ' + $_.Exception.Message.Substring(0, 60)) }
try { $pub2 = (Invoke-WebRequest -Uri 'http://100.100.100.200/latest/meta-data/eipvpc/eip-ipv4-address' -UseBasicParsing -TimeoutSec 5).Content; Write-Host ('eip_meta=' + $pub2) } catch { Write-Host ('eip_meta_err') }
try { $pub3 = (Invoke-WebRequest -Uri 'http://100.100.100.200/latest/meta-data/public-ipv4' -UseBasicParsing -TimeoutSec 5).Content; Write-Host ('pub_meta=' + $pub3) } catch { Write-Host ('pub_meta_err') }
Write-Host '===== 全部 nginx 进程 ====='
Get-Process nginx -ErrorAction SilentlyContinue | ForEach-Object { Write-Host ('proc pid=' + $_.Id + ' start=' + $_.StartTime.ToString('HH:mm:ss')) }
Write-Host '===== 全部 443 监听(含 IPv6) ====='
netstat -ano | Select-String ':443 ' | Where-Object { $_ -match 'LISTENING' } | ForEach-Object { Write-Host $_.Line.Trim() }
Write-Host 'IP443-DONE'