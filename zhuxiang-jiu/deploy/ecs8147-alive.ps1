# [紧急探活] ECS 本机状态: nginx/backend/端口/进程
$ErrorActionPreference = 'Continue'
Write-Host ('nginx_proc=' + (Get-Process nginx -ErrorAction SilentlyContinue).Count)
Write-Host ('backend_svc=' + (Get-Service backend8147).Status)
$h = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' 'http://127.0.0.1/api/decision/health'
Write-Host ('health_local=' + $h)
$p = curl.exe -s -o NUL -w '%{http_code}' -m 10 'http://127.0.0.1/products.html'
Write-Host ('products_local=' + $p)
$ext = curl.exe -s -o NUL -w '%{http_code}' -m 10 'https://8.147.66.237/products.html'
Write-Host ('ext_ip443=' + $ext)
$ext2 = curl.exe -s -o NUL -w '%{http_code}' -m 10 'http://8.147.66.237/products.html'
Write-Host ('ext_ip80=' + $ext2)
netstat -ano | Select-String ':443 ' | Where-Object { $_ -match 'LISTENING' } | ForEach-Object { Write-Host $_.Line.Trim() }
Write-Host 'ALIVE-CHECK-DONE'