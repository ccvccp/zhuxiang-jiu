# ECS: 图集三图 + app.html 部署 + 本地Redis gallery
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/gallery-20261019.tgz' -OutFile C:\tmp8147\gal.tgz -UseBasicParsing
Copy-Item C:\www\dist\app.html C:\www\dist\app.html.bak-gallery -Force
cmd /c "tar -xzf C:\tmp8147\gal.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$app = [IO.File]::ReadAllText('C:\www\dist\app.html')
Write-Host ('app.html 图集补丁: ' + ($app -match '__galStrip'))
$imgN = (Get-ChildItem 'C:\www\dist\images\products' -File).Count
Write-Host ('images/products: ' + $imgN)
$py = @'
import json, redis, urllib.request, traceback
out = []
try:
    r = redis.Redis.from_url('redis://127.0.0.1:6379/0?protocol=2', decode_responses=True)
    K = 'zhuxiang:product:ZX42-2026L07'
    open(r'C:\tmp8147\zx42-gallery-bak.json', 'w', encoding='utf-8').write(r.hget(K, 'images') or '')
    r.hset(K, 'images', json.dumps({
        'main': '/images/products/zx42-classic-front.jpg',
        'gallery': ['/images/products/zx42-classic-back.jpg',
                    '/images/products/zx42-classic-box.jpg',
                    '/images/products/zx42-classic-fullset.jpg']}))
    d = json.loads(urllib.request.urlopen(
        'http://127.0.0.1:8000/api/product/ZX42-2026L07', timeout=10).read().decode('utf-8'))
    p = d.get('product') or d
    im = p.get('images') or {}
    out.append('main: ' + str(im.get('main')))
    out.append('gallery: ' + str(len(im.get('gallery') or [])))
except Exception:
    out.append(traceback.format_exc())
open(r'C:\tmp8147\gal-result.txt', 'w', encoding='utf-8').write('\n'.join(out))
'@
[IO.File]::WriteAllText('C:\tmp8147\gal.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\gal.py
Get-Content C:\tmp8147\gal-result.txt -Encoding UTF8 | ForEach-Object { Write-Host $_ }
Write-Host 'GALLERY-ECS-DONE'
