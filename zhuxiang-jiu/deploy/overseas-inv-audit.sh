#!/bin/bash
# 海外: 全量商品库存盘点(API 口径)
set -e
echo "=== 海外 /api/product/list 库存盘点 ==="
curl -s "http://127.0.0.1:8000/api/product/list?page=1&page_size=50" | python3 -c "
import sys, json
for p in json.load(sys.stdin).get('products') or []:
    st = p.get('stock')
    flag = ' <-- 零库存' if (st or 0) <= 0 else ''
    print('%-16s %-28s stock=%s%s' % (p.get('product_id'), p.get('name'), st, flag))
"
echo "=== Redis inventory 键值 ==="
R="docker exec zhuxiang-redis-1 redis-cli"
for k in $($R --scan --pattern 'zhuxiang:inventory:*'); do
  echo "$k -> $($R hgetall $k | tr '\n' ' ')"
done
