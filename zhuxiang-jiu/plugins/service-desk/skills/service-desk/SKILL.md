---
name: service-desk
description: 知识检索、优惠组合与小竹助手问答
metadata:
  display_name: 智能客服
  display_description: 知识检索、优惠组合与小竹助手问答
---
## 触发
用户提出售前售后问题或要求转人工时。

## 工具调用
- `zs.search`
- `xiaozhu.help`
- `coupon.best_combo`

## 参数
zs.search 传 query; coupon.best_combo 传 cart_total 与 sku_ids。

## 默认
先检索知识库, 命中不足再转人工。

## 失败
检索无结果时如实告知并给出人工入口, 不编造政策。

## 规划能力
- `chat.human`: 规划中, 未上线。
- `kb.write`: 规划中, 未上线。
