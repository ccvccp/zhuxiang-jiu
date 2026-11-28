# ECS 部署 42°经典实拍主图 + 本地Redis ZX42-2026L07 更新
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/zxcf-20261019.tgz' -OutFile C:\tmp8147\zxcf.tgz -UseBasicParsing
cmd /c "tar -xzf C:\tmp8147\zxcf.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$img = curl.exe -s -o NUL -w '%{http_code} %{size_download}' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/images/products/zx42-classic-front.jpg'
Write-Host ("图片: " + $img)
$py = @'
import json, redis, urllib.request, traceback
out = []
try:
    r = redis.Redis.from_url('redis://127.0.0.1:6379/0?protocol=2', decode_responses=True)
    k = 'zhuxiang:product:ZX42-2026L07'
    old = r.hget(k, 'images')
    open(r'C:\tmp8147\zx42-front-bak.json', 'w', encoding='utf-8').write(old or '')
    r.hset(k, 'images', json.dumps({'main': '/images/products/zx42-classic-front.jpg', 'gallery': []}))
    out.append('redis set: ' + str(r.hget(k, 'images')))
    raw = urllib.request.urlopen('http://127.0.0.1:8000/api/product/list', timeout=10).read().decode('utf-8')
    for p in json.loads(raw).get('products') or []:
        if p.get('product_id') == 'ZX42-2026L07':
            out.append('api: ' + str(p.get('image')))
except Exception:
    out.append(traceback.format_exc())
open(r'C:\tmp8147\zxcf-result.txt', 'w', encoding='utf-8').write('\n'.join(out))
'@
[IO.File]::WriteAllText('C:\tmp8147\zcf.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\zcf.py
Get-Content C:\tmp8147\zxcf-result.txt -Encoding UTF8 | ForEach-Object { Write-Host $_ }
Write-Host 'ZXCF-ECS-DONE'
