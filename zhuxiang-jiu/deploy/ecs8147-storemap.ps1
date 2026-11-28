param()
# ECS 部署 store-map.html(20261020) 门店导航页
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/store-map-20261020.html' -OutFile C:\www\dist\store-map.html -UseBasicParsing
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' http://127.0.0.1/store-map.html
Write-Host "store-map.html http=$code"
Write-Host 'STOREMAP-ECS-DONE'
