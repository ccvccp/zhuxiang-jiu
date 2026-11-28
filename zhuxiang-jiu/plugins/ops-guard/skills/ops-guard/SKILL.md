---
name: ops-guard
description: 健康巡检、异常告警与受控动作(工具未上线)
metadata:
  display_name: 运营守护
  display_description: 健康巡检、异常告警与受控动作(工具未上线)
---
## 触发
值班人员询问系统健康度或收到告警时。

## 工具调用
当前无已上线工具; 不得在会话中承诺可执行。

## 参数
alert_id、service、window_minutes。

## 默认
默认观察窗口 15 分钟。

## 失败
写动作必须人工二次确认; 未上线工具不得触发。

## 规划能力
- `health_probe`: 规划中, 未上线。
- `anomaly_alert`: 规划中, 未上线。
- `invoke_action`: 规划中, 未上线。
