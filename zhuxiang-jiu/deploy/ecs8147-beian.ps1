param()
# ECS: 下载注入脚本 -> 注入备案页脚 -> 验证
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/inject_beian.py' -OutFile C:\www\visual\inject_beian.py -UseBasicParsing
C:\Python312\python.exe C:\www\visual\inject_beian.py C:\www\dist
foreach ($f in @('index.html','official.html','store-map.html','visual.html')) {
    $c = [IO.File]::ReadAllText("C:\www\dist\$f")
    $has = ($c -match '2026059492')
    $code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' "http://127.0.0.1/$f"
    Write-Host "$f beian=$has http=$code"
}
Write-Host 'BEIAN-ECS-DONE'
