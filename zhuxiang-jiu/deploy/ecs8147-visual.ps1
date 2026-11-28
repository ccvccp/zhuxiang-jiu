param()
# ECS 部署拍照识别服务(20261020): 解包 -> nssm 服务 -> 验证本机 API
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path C:\tmp8147, C:\www\visual | Out-Null
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/visual-ecs-20261020b.tgz' -OutFile C:\tmp8147\v.tgz -UseBasicParsing
cmd /c "tar -xzf C:\tmp8147\v.tgz -C C:\www\visual 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! tar fail'; exit 1 }
Copy-Item C:\www\visual\visual.html C:\www\dist\visual.html -Force
# nssm 探测: backend8147 服务本身由 nssm 托管, 从其 PathName 拿全路径
$nssm = (Get-CimInstance Win32_Service -Filter "Name='backend8147'").PathName -replace '"',''
if (-not $nssm) { $nssm = 'nssm' } else { $nssm = $nssm.Split(' ')[0] }
Write-Host "nssm=$nssm"
# 幂等清理(不存在时 sc 报错无妨, 避免 nssm status 非零退出码炸脚本)
sc.exe stop VisualSearch 2>&1 | Out-Null
sc.exe delete VisualSearch 2>&1 | Out-Null
& $nssm install VisualSearch C:\Python312\python.exe C:\www\visual\visual_server.py
& $nssm set VisualSearch AppDirectory C:\www\visual
& $nssm set VisualSearch AppEnvironmentExtra VISUAL_PORT=8200 VISUAL_PKG_DIR=C:\www\visual
& $nssm set VisualSearch Start SERVICE_AUTO_START
& $nssm start VisualSearch | Out-Null
Start-Sleep 4
$h = curl.exe -s -m 8 http://127.0.0.1:8200/healthz
$hp = curl.exe -s -m 8 -o NUL -w '%{http_code}' -H 'Host: zxjiu.com' http://127.0.0.1/visual.html
Write-Host "healthz=$h visual.html=$hp"
Write-Host 'VISUAL-ECS-DONE'
