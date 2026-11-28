---
name: trade-order
description: 订单查询、备注与退款申请(工具未上线)
metadata:
  display_name: 交易订单
  display_description: 订单查询、备注与退款申请(工具未上线)
---
## 触发
用户询问订单状态、修改备注或申请退款时。

## 工具调用
当前无已上线工具; 不得在会话中承诺可执行。

## 参数
order_id 必填; 退款需 reason 与金额。

## 默认
无订单号时先请用户提供下单手机号后四位。

## 失败
工具未上线时不得承诺退款时效, 转人工客服。

## 规划能力
- `order.query`: 规划中, 未上线。
- `order.remark`: 规划中, 未上线。
- `refund.apply`: 规划中, 未上线。
