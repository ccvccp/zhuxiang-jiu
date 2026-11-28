# ECS 商城SPA补丁(app.html: 热销真图+详情大图完整显示)
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/appfix-20261019.tgz' -OutFile C:\tmp8147\appfix.tgz -UseBasicParsing
Copy-Item C:\www\dist\app.html C:\www\dist\app.html.bak-20261019 -Force
cmd /c "tar -xzf C:\tmp8147\appfix.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$c = [IO.File]::ReadAllText('C:\www\dist\app.html')
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/app.html'
Write-Host ('app.html: 热销补丁=' + ($c -match 'hotThumb') + ' contain=' + ($c -match 'object-fit:contain') + ' http=' + $code)
Write-Host 'APPFIX-ECS-DONE'
