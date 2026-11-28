#!/bin/bash
# 海外: 补 45° 经典库存键(不删历史兼容键) + 验证
set -e
R="docker exec zhuxiang-redis-1 redis-cli"
K="zhuxiang:inventory:ZX45-2026L05"
echo "修复前: $($R exists $K)"
$R hset $K stock 300 reserved 0 > /dev/null
echo "修复后: $($R hgetall $K | tr '\n' ' ')"
sleep 1
curl -s "http://127.0.0.1:8000/api/product/list?page=1&page_size=50" | python3 -c "
import sys, json
for p in json.load(sys.stdin).get('products') or []:
    if p.get('product_id') == 'ZX45-2026L05':
        print('API 45° 经典 stock =', p.get('stock'))
"
echo "全量零库存复查(应为空):"
curl -s "http://127.0.0.1:8000/api/product/list?page=1&page_size=50" | python3 -c "
import sys, json
zero = [p['product_id'] for p in json.load(sys.stdin).get('products') or [] if (p.get('stock') or 0) <= 0]
print(zero if zero else 'NONE')
"
