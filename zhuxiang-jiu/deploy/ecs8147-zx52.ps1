# ECS: 52°经典款图片 + 本地Redis 新增
$ErrorActionPreference = 'Stop'
Invoke-WebRequest 'https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com/deploy/frontend/zx52-20261019.tgz' -OutFile C:\tmp8147\zx52.tgz -UseBasicParsing
cmd /c "tar -xzf C:\tmp8147\zx52.tgz -C C:\www\dist 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Host '!! 解压失败'; exit 1 }
$img = curl.exe -s -o NUL -w '%{http_code} %{size_download}B' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/images/products/zx52-classic-front.jpg'
Write-Host ("图片: " + $img)
$py = @'
import json, redis, urllib.request, traceback
out = []
try:
    r = redis.Redis.from_url('redis://127.0.0.1:6379/0?protocol=2', decode_responses=True)
    PK = 'zhuxiang:product:ZX52-2026L08'
    IK = 'zhuxiang:inventory:ZX52-2026L08'
    m = {
      'product_id': 'ZX52-2026L08', 'name': '竹奕·竹香经典 52° 500ml', 'subtitle': '经典高度·醇厚劲爽',
      'brand': '竹奕', 'series': '经典系列', 'alcohol': '52', 'volume': '500ml',
      'price': '468', 'original_price': '568', 'member_price': '421.2', 'svip_price': '397.8',
      'sales_monthly': '0', 'sales_total': '0', 'rating_avg': '5.0', 'rating_count': '0',
      'tags': '["主打", "热销"]', 'scenes': '["老友小聚", "商务宴请"]', 'status': 'on_sale',
      'origin': '山东泰安', 'featured': '1', 'hot_rank': '2',
      'images': '{"main":"/images/products/zx52-classic-front.jpg","gallery":[]}',
      'attributes': '{"aroma":"竹香型","process":"固态发酵·古法酿造","alcohol":"52°","volume":"500ml","origin":"山东泰安","ingredients":"泰山泉水·优质高粱·大米·小麦·竹叶提取物","storage":"阴凉·避光·直立存放","taste":"醇厚劲爽·回味悠长"}',
      'created_at': '2026-10-19T00:00:00+00:00',
      'description': '经典系列高度款，52°市场在售经典产品，醇厚劲爽，宴请尽兴之选。',
    }
    r.hset(PK, mapping=m)
    r.hset(IK, mapping={'stock': '520', 'reserved': '0'})
    out.append('redis: ' + str(r.hget(PK, 'name')) + ' stock=' + str(r.hget(IK, 'stock')))
    raw = urllib.request.urlopen('http://127.0.0.1:8000/api/product/list?page=1&page_size=50', timeout=10).read().decode('utf-8')
    ps = json.loads(raw).get('products') or []
    out.append('api total: %d' % len(ps))
    for p in ps:
        if p.get('product_id') == 'ZX52-2026L08':
            out.append('api: %s | %s | stock %s' % (p.get('name'), p.get('image'), p.get('stock')))
except Exception:
    out.append(traceback.format_exc())
open(r'C:\tmp8147\zx52-result.txt', 'w', encoding='utf-8').write('\n'.join(out))
'@
[IO.File]::WriteAllText('C:\tmp8147\zx52.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\zx52.py
Get-Content C:\tmp8147\zx52-result.txt -Encoding UTF8 | ForEach-Object { Write-Host $_ }
Write-Host 'ZX52-ECS-DONE'
