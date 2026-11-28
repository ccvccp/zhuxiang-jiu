#!/bin/bash
# [双端一致性巡检-海外探测] 输出 KV 行供本地比对
echo "api_total=$(curl -s http://127.0.0.1:8000/api/product/list?page=1\&page_size=50 | python3 -c "
import sys, json
ps = json.load(sys.stdin).get('products') or []
loc = sum(1 for p in ps if (p.get('image') or '').startswith('/images/'))
print(len(ps))
")"
echo "api_local=$(curl -s http://127.0.0.1:8000/api/product/list?page=1\&page_size=50 | python3 -c "
import sys, json
ps = json.load(sys.stdin).get('products') or []
print(sum(1 for p in ps if (p.get('image') or '').startswith('/images/')))
")"
echo "api_ext=$(curl -s http://127.0.0.1:8000/api/product/list?page=1\&page_size=50 | python3 -c "
import sys, json
ps = json.load(sys.stdin).get('products') or []
print(sum(1 for p in ps if 'mchost' in (p.get('image') or '')))
")"
echo "imgs=$(ls /var/www/zxjiu/dist/images/products | wc -l)"
echo "idx_mark=$(grep -c 'data-hadd' /var/www/zxjiu/dist/index.html)"
echo "app_v=$(grep -c 'b984e24b.js?v=' /var/www/zxjiu/dist/app.html)"
echo "redis_products=$(docker exec zhuxiang-redis-1 redis-cli --scan --pattern 'zhuxiang:product:*' | grep -v -E 'review|categories' | wc -l)"
echo "stock_zero=$(curl -s http://127.0.0.1:8000/api/product/list?page=1\&page_size=50 | python3 -c "
import sys, json
ps = json.load(sys.stdin).get('products') or []
zero = [p['product_id'] for p in ps if (p.get('stock') or 0) <= 0]
print(len(zero))
")"
