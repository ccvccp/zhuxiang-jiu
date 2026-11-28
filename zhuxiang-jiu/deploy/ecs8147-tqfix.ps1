# ECS: totalQty 兜底补丁(app.html)
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/tqfix-20261019.tgz' -OutFile C:\tmp8147\tq.tgz -UseBasicParsing
Copy-Item C:\www\dist\app.html C:\www\dist\app.html.bak-tq -Force
cmd /c "tar -xzf C:\tmp8147\tq.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$c = [IO.File]::ReadAllText('C:\www\dist\app.html')
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/app.html'
Write-Host ('app.html: totalQty兜底=' + ($c -match 'window\.totalQty') + ' 补丁完整=' + (($c -match '__galStrip') -and ($c -match '__merchantLine')) + ' http=' + $code)
Write-Host 'TQFIX-ECS-DONE'
