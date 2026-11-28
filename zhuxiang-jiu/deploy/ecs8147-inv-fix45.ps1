# ECS: 本地Redis 补 45° 库存键 + 全量零库存验证
$ErrorActionPreference = 'Stop'
$py = @'
import json, redis, urllib.request, traceback
out = []
try:
    r = redis.Redis.from_url('redis://127.0.0.1:6379/0?protocol=2', decode_responses=True)
    K = 'zhuxiang:inventory:ZX45-2026L05'
    out.append('exists before: %s' % r.exists(K))
    r.hset(K, mapping={'stock': '300', 'reserved': '0'})
    out.append('after: %s' % dict(r.hgetall(K)))
    raw = urllib.request.urlopen(
        'http://127.0.0.1:8000/api/product/list?page=1&page_size=50', timeout=10).read().decode('utf-8')
    ps = json.loads(raw).get('products') or []
    for p in ps:
        if p.get('product_id') == 'ZX45-2026L05':
            out.append('API 45 stock = %s' % p.get('stock'))
    zero = [p['product_id'] for p in ps if (p.get('stock') or 0) <= 0]
    out.append('zero list: %s' % (zero if zero else 'NONE'))
except Exception:
    out.append(traceback.format_exc())
open(r'C:\tmp8147\inv45.txt', 'w', encoding='utf-8').write('\n'.join(out))
'@
[IO.File]::WriteAllText('C:\tmp8147\inv45.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\inv45.py
Get-Content C:\tmp8147\inv45.txt -Encoding UTF8 | ForEach-Object { Write-Host $_ }
Write-Host 'INV45-ECS-DONE'
