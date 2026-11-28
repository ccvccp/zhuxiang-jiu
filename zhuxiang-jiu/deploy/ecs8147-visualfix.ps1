param()
# ECS 拍照识别服务诊断+修复(20261020): 服务日志重定向/手动拉起诊断 + nginx -p reload + API 验证
$ErrorActionPreference = 'Stop'
$nssm = 'C:\nginx\nssm.exe'
New-Item -ItemType Directory -Force -Path C:\tmp8147, C:\www\visual\logs | Out-Null

# 1) 手动拉起诊断(8201 端口, 排除 nssm 因素)
$env:VISUAL_PORT = '8201'; $env:VISUAL_PKG_DIR = 'C:\www\visual'
$p = Start-Process C:\Python312\python.exe -ArgumentList 'C:\www\visual\visual_server.py' -PassThru -NoNewWindow -RedirectStandardOutput C:\tmp8147\vo.txt -RedirectStandardError C:\tmp8147\ve.txt
Start-Sleep 3
$hz = curl.exe -s -m 5 http://127.0.0.1:8201/healthz
Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
Write-Host "manual-healthz=$hz"
Write-Host ("stdout: " + ((Get-Content C:\tmp8147\vo.txt -ErrorAction SilentlyContinue) -join ' / '))
Write-Host ("stderr: " + ((Get-Content C:\tmp8147\ve.txt -ErrorAction SilentlyContinue) -join ' / '))

# 2) nssm 服务: 补日志重定向并重启
& $nssm set VisualSearch AppStdout C:\www\visual\logs\out.log | Out-Null
& $nssm set VisualSearch AppStderr C:\www\visual\logs\err.log | Out-Null
sc.exe stop VisualSearch 2>&1 | Out-Null
Start-Sleep 2
sc.exe start VisualSearch 2>&1 | Out-Null
Start-Sleep 5
$st = sc.exe query VisualSearch | Select-String 'STATE'
Write-Host ("svc-state: " + $st)
$h2 = curl.exe -s -m 8 http://127.0.0.1:8200/healthz
Write-Host "svc-healthz=$h2"
Write-Host ("svc-err-log: " + ((Get-Content C:\www\visual\logs\err.log -Tail 5 -ErrorAction SilentlyContinue) -join ' / '))

# 3) nginx: -p 前缀修复后 test+reload(经 cmd 包装防 PS5 stderr Stop)
$t = cmd /c "C:\nginx\nginx.exe -t -p C:\nginx\ 2>&1"
Write-Host ("nginx-t: " + ($t -join ' | '))
if ($LASTEXITCODE -ne 0) { Write-Host '!! nginx-t fail, 不 reload'; exit 1 }
cmd /c "C:\nginx\nginx.exe -s reload -p C:\nginx\ 2>&1" | Out-Null
Start-Sleep 2
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
$body = curl.exe -s -m 8 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
Write-Host "api-code=$code api-body=$body"
Write-Host 'VISUALFIX-ECS-DONE'
