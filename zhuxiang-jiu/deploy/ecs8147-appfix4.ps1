# ECS 商城SPA补丁v2(app.html: aspectFill真实现修复-静态定位+contain完整显示)
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/appfix2-20261019.tgz' -OutFile C:\tmp8147\appfix2.tgz -UseBasicParsing
cmd /c "tar -xzf C:\tmp8147\appfix2.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$c = [IO.File]::ReadAllText('C:\www\dist\app.html')
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/app.html'
Write-Host ('app.html: 新CSS=' + ($c -match 'position:static!important') + ' 旧CSS清除=' + (-not ($c -match 'taro-image__img')) + ' http=' + $code)
Write-Host 'APPFIX2-ECS-DONE'
