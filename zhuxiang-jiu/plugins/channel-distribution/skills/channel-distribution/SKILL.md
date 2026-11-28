---
name: channel-distribution
description: 分销铺货、佣金结算与溯源(工具未上线)
metadata:
  display_name: 渠道分销
  display_description: 分销铺货、佣金结算与溯源(工具未上线)
---
## 触发
分销商要求铺货、查佣金或扫码溯源时。

## 工具调用
当前无已上线工具; 不得在会话中承诺可执行。

## 参数
task_id、distributor_id、sku_id。

## 默认
默认按最近一次结算周期查询。

## 失败
工具未上线时引导至分销后台, 不口头承诺佣金。

## 规划能力
- `distribute_product`: 规划中, 未上线。
- `settle_commission`: 规划中, 未上线。
- `trace_scan`: 规划中, 未上线。
