param()
# ECS nginx 挂 /api/visual/ 反代(20261020): 双 server 段幂等插入 + reload
$ErrorActionPreference = 'Stop'
$conf = 'C:\nginx\conf\nginx.conf'
Copy-Item $conf "$conf.bak-visual" -Force
$c = [IO.File]::ReadAllText($conf)
if ($c -notmatch '/api/visual/') {
    $block = "location ^~ /api/visual/ { proxy_pass http://127.0.0.1:8200; proxy_set_header Host `$host; proxy_read_timeout 60s; client_max_body_size 16m; }`r`n        "
    $c = $c -replace [regex]::Escape('location ^~ /js/'), ($block + 'location ^~ /js/')
    [IO.File]::WriteAllText($conf, $c, (New-Object Text.UTF8Encoding($false)))
    Write-Host 'NGINX-CONF-INSERTED'
} else { Write-Host 'NGINX-CONF-ALREADY' }
$t = & C:\nginx\nginx.exe -t -c $conf 2>&1
Write-Host ("nginx-t: " + ($t -join ' | '))
if ($LASTEXITCODE -ne 0) { Copy-Item "$conf.bak-visual" $conf -Force; Write-Host '!! conf 回滚'; exit 1 }
& C:\nginx\nginx.exe -s reload -c $conf 2>&1 | Out-Null
Start-Sleep 2
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
$h = curl.exe -s -m 8 -H 'Host: zxjiu.com' http://127.0.0.1/api/visual/healthz
Write-Host "api-code=$code api-body=$h"
Write-Host 'NGINX-VISUAL-ECS-DONE'
