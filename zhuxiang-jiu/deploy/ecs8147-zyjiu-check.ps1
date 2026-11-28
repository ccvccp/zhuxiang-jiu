param()
# ECS 验证 zyjiu.com 本机服务(80 响应 + 443 现有证书域名)
$h80 = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' http://127.0.0.1/
$h80v = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' http://127.0.0.1/visual.html
$cert = cmd /c "echo | openssl s_client -connect 127.0.0.1:443 -servername zyjiu.com 2>nul | openssl x509 -noout -subject -dates 2>&1"
Write-Host "http80=/ -> $h80 ; /visual.html -> $h80v"
Write-Host "cert443(zyjiu SNI): $cert"
$cert2 = cmd /c "echo | openssl s_client -connect 127.0.0.1:443 -servername zxjiu.com 2>nul | openssl x509 -noout -subject -dates 2>&1"
Write-Host "cert443(zxjiu SNI): $cert2"
Write-Host 'ECS-ZYJIU-CHECK-DONE'
