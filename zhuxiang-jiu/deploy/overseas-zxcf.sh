#!/bin/bash
# 海外 Redis: ZX42-2026L07 主图 -> 实拍图 zx42-classic-front.jpg
set -e
R="docker exec zhuxiang-redis-1 redis-cli"
K="zhuxiang:product:ZX42-2026L07"
$R hget "$K" images > /tmp/zx42-front-bak.json
$R hset "$K" images '{"main":"/images/products/zx42-classic-front.jpg","gallery":[]}' > /dev/null
echo "redis: $($R hget $K images)"
echo "img http: $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/images/products/zx42-classic-front.jpg)"
curl -s http://127.0.0.1:8000/api/product/list | python3 -c "
import sys, json
for p in json.load(sys.stdin).get('products') or []:
    if p.get('product_id') == 'ZX42-2026L07':
        print('api:', p.get('image'))
"
