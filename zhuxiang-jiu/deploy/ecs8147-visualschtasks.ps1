param()
# ECS 拍照识别服务: 弃 nssm 改 schtasks(ONSTART 自启; server 默认参数即 8200/C:\www\visual)
$ErrorActionPreference = 'Stop'
cmd /c "sc stop VisualSearch 2>nul & sc delete VisualSearch 2>nul & schtasks /Delete /TN VisualSearch /F 2>nul" | Out-Null
schtasks /Create /TN VisualSearch /TR "C:\Python312\python.exe C:\www\visual\visual_server.py" /SC ONSTART /RU SYSTEM /RL HIGHEST /F | Out-Null
cmd /c "schtasks /Run /TN VisualSearch" | Out-Null
Start-Sleep 5
$h = curl.exe -s -m 8 http://127.0.0.1:8200/healthz
Write-Host "svc-healthz=$h"
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
$body = curl.exe -s -m 8 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
Write-Host "api-code=$code api-body=$body"
Write-Host 'VISUAL-SCHTASKS-ECS-DONE'
