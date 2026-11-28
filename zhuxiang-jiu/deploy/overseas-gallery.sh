#!/bin/bash
# 海外: ZX42-2026L07 图集 gallery 写入(背面/瓶及盒/全套)
set -e
R="docker exec zhuxiang-redis-1 redis-cli"
K="zhuxiang:product:ZX42-2026L07"
$R hget $K images > /tmp/zx42-gallery-bak.json
$R hset $K images '{"main":"/images/products/zx42-classic-front.jpg","gallery":["/images/products/zx42-classic-back.jpg","/images/products/zx42-classic-box.jpg","/images/products/zx42-classic-fullset.jpg"]}' > /dev/null
echo "images: $($R hget $K images)"
echo "detail api:"
curl -s http://127.0.0.1:8000/api/product/ZX42-2026L07 | python3 -c "
import sys, json
d = json.load(sys.stdin)
p = d.get('product') or d
im = p.get('images') or {}
print('main:', im.get('main'))
print('gallery:', im.get('gallery'))
"
for f in zx42-classic-back.jpg zx42-classic-box.jpg zx42-classic-fullset.jpg; do
  echo "$f: $(curl -sk -o /dev/null -w '%{http_code}' https://zyjiu.com/images/products/$f)"
done
