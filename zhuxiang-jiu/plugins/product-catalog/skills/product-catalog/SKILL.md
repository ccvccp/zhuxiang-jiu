---
name: product-catalog
description: 商品建档、价格查询、促销试算与酒类知识检索
metadata:
  display_name: 商品与素材
  display_description: 商品建档、价格查询、促销试算与酒类知识检索
---
## 触发
商家询问商品价格、促销、酒款资料或要新建商品时。

## 工具调用
- `product.new`
- `product.price`
- `promo.query`
- `wine.recommend`
- `wine.craft`
- `wine.verify`
- `wine.reviews`

## 参数
product.price 传 sku_id; promo.query 传 sku_id 与数量; wine.* 传酒款名称。

## 默认
未给 sku_id 时先调用 zs.search 定位商品再询问确认。

## 失败
工具返回错误时如实转述, 不编造价格或库存。

## 规划能力
- `ingest_material`: 规划中, 未上线。
- `batch_edit`: 规划中, 未上线。
