#!/bin/bash
# 海外: 新增 52°经典款(product hash + inventory hash)并验证
set -e
R="docker exec zhuxiang-redis-1 redis-cli"
PK="zhuxiang:product:ZX52-2026L08"
IK="zhuxiang:inventory:ZX52-2026L08"

if [ -n "$($R exists $PK)" ] && [ "$($R exists $PK)" = "1" ]; then
  $R hgetall $PK > /tmp/zx52-bak.txt
fi

$R hset $PK \
  product_id "ZX52-2026L08" \
  name "竹奕·竹香经典 52° 500ml" \
  subtitle "经典高度·醇厚劲爽" \
  brand "竹奕" \
  series "经典系列" \
  alcohol 52 \
  volume "500ml" \
  price 468 \
  original_price 568 \
  member_price 421.2 \
  svip_price 397.8 \
  sales_monthly 0 \
  sales_total 0 \
  rating_avg 5.0 \
  rating_count 0 \
  tags '["主打", "热销"]' \
  scenes '["老友小聚", "商务宴请"]' \
  status "on_sale" \
  origin "山东泰安" \
  featured 1 \
  hot_rank 2 \
  images '{"main":"/images/products/zx52-classic-front.jpg","gallery":[]}' \
  attributes '{"aroma":"竹香型","process":"固态发酵·古法酿造","alcohol":"52°","volume":"500ml","origin":"山东泰安","ingredients":"泰山泉水·优质高粱·大米·小麦·竹叶提取物","storage":"阴凉·避光·直立存放","taste":"醇厚劲爽·回味悠长"}' \
  created_at "2026-10-19T00:00:00+00:00" \
  description "经典系列高度款，52°市场在售经典产品，醇厚劲爽，宴请尽兴之选。" > /dev/null

$R hset $IK stock 520 reserved 0 > /dev/null
echo "product: $($R hget $PK name)"
echo "inventory: $($R hget $IK stock)"

sleep 1
echo "API:"
curl -s http://127.0.0.1:8000/api/product/list | python3 -c "
import sys, json
ps = json.load(sys.stdin).get('products') or []
print('total:', len(ps))
for p in ps:
    if p.get('product_id') == 'ZX52-2026L08':
        print(p.get('name'), '| ¥%s' % p.get('price'), '|', p.get('image'), '| stock', p.get('stock'))
"
echo "img: $(curl -sk -o /dev/null -w '%{http_code} %{size_download}B' https://zyjiu.com/images/products/zx52-classic-front.jpg)"
