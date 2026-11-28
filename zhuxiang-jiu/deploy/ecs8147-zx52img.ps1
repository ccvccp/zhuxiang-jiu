param()
# ECS zx52 四张新图部署(20261020)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path C:\tmp8147 | Out-Null
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/zx52img-20261020.tgz' -OutFile C:\tmp8147\z5.tgz -UseBasicParsing
Push-Location C:\www\dist
try { cmd /c "tar -xzf C:\tmp8147\z5.tgz -C C:\www\dist 2>&1" } finally { Pop-Location }
if ($LASTEXITCODE -ne 0) { Write-Host '!! tar fail'; exit 1 }
foreach ($f in @('zx52-classic-front.jpg','zx52-classic-back.jpg','zx52-classic-box.jpg','zx52-classic-boxside.jpg')) {
    $p = "C:\www\dist\images\products\$f"
    $h = (Get-FileHash $p -Algorithm SHA256).Hash.Substring(0,12).ToLower()
    $code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' "http://127.0.0.1/images/products/$f"
    Write-Host "$f sha=$h http=$code"
}
Write-Host 'ZX52IMG-ECS-DONE'
