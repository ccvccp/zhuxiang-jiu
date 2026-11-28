# [nginx 单套化] 清理双 master: 全杀进程, nssm 服务(nginx8147)自动拉起单套
$ErrorActionPreference = 'Continue'
Stop-Process -Name nginx -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 5
$svc = Get-Service nginx8147
Write-Host ('svc_status_after_kill=' + $svc.Status)
if ($svc.Status -ne 'Running') {
    Start-Service nginx8147
    Start-Sleep -Seconds 4
    Write-Host ('svc_restarted=' + (Get-Service nginx8147).Status)
}
Start-Sleep -Seconds 3
$procs = Get-Process nginx -ErrorAction SilentlyContinue
Write-Host ('workers_final=' + $procs.Count)
foreach ($h in @('zyjiu.com', 'www.zyjiu.com')) {
    try {
        $tcp = New-Object Net.Sockets.TcpClient($h, 443)
        $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, { param($a,$b,$c,$d) $true })
        $ssl.AuthenticateAsClient($h)
        $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
        Write-Host ($h + ' expire=' + $cert.NotAfter.ToString('yyyy-MM-dd'))
        $ssl.Dispose(); $tcp.Dispose()
    } catch { Write-Host ($h + ' ERR: ' + $_.Exception.Message.Substring(0, 80)) }
}
# health 探活
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' 'http://127.0.0.1/api/decision/health'
Write-Host ('health=' + $code)
Write-Host 'NGINX-SINGLE-DONE'