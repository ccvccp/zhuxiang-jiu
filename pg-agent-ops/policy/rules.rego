# 契约 §8.2 L2 版策略原文（保留作为权威语义参照）。
# 生产运行使用 policy/engine.py 的确定性 Python 引擎 1:1 实现本文件语义
# （Windows 无 OPA 官方二进制；偏差已在开发文档记录）。
package ops.autonomy

config := {
    "emergency_lock":     false,
    "l2_confidence_min":  80,
    "l1_confidence_min":  70,
    "peak_hour_start":    20,
    "peak_hour_end":      23,
    "maintain_hour_start": 2,
    "maintain_hour_end":   4,
    "max_consec_fail":     2
}

action_meta := {
    "clean_pg_log":     {"risk": "low",    "max_autonomy": "L2", "allow_l2": true},
    "vacuum_analyze":   {"risk": "low",    "max_autonomy": "L2", "allow_l2": true},
    "pg_backup_dump":   {"risk": "medium", "max_autonomy": "L1", "allow_l2": false},
    "essd_modify_iops": {"risk": "medium", "max_autonomy": "L1", "allow_l2": false},
    "drop_table":       {"risk": "black",  "max_autonomy": "L0", "allow_l2": false}
}

ts_ns  := time.parse_ns(input.ts)
hour   := time.hour(ts_ns)

is_peak_window {
    hour >= config.peak_hour_start
    hour < config.peak_hour_end
}

is_maintain_window {
    hour >= config.maintain_hour_start
    hour < config.maintain_hour_end
}

time_ok_for_l2 {
    is_maintain_window
}
time_ok_for_l2 {
    input.is_maintain_override == true
}

is_circuit_tripped {
    input.recent_fail_count >= config.max_consec_fail
}

is_black_action { action_meta[input.action_key].risk == "black" }
action_support_l2 { action_meta[input.action_key].allow_l2 == true }
conf_ok_l2 { input.confidence >= config.l2_confidence_min }
conf_ok_l1 { input.confidence >= config.l1_confidence_min }

default route := "L0"
default route_reason := "不满足任何自治条件，仅 L0 建议"

route := "L0" { config.emergency_lock == true }
route_reason := "全局紧急锁开启，强制 L0 仅建议" { config.emergency_lock == true }

route := "L0" { is_black_action }
route_reason := "黑名单高危动作，禁止执行" { is_black_action }

route := "L2" {
    action_support_l2
    conf_ok_l2
    time_ok_for_l2
    not is_peak_window
    not is_circuit_tripped
}
route_reason := "全部校验通过：低风险、置信达标、维护窗口内、无熔断，L2 自动执行" {
    route == "L2"
}

route := "L1" {
    action_support_l2
    conf_ok_l2
    not time_ok_for_l2
}
route_reason := "可 L2 动作，但不在维护窗口，降级 L1 人工审批" {
    action_support_l2
    conf_ok_l2
    not time_ok_for_l2
}

route := "L1" {
    action_support_l2
    conf_ok_l2
    is_circuit_tripped
}
route_reason := "近期连续执行失败，熔断降级 L1 人工审批" {
    action_support_l2
    conf_ok_l2
    is_circuit_tripped
}

route := "L1" {
    action_support_l2
    conf_ok_l1
    not conf_ok_l2
}
route_reason := "置信分介于 L1 与 L2 阈值之间，降级 L1 人工审批" {
    action_support_l2
    conf_ok_l1
    not conf_ok_l2
}

route := "L1" {
    action_meta[input.action_key].max_autonomy == "L1"
    conf_ok_l1
}
route_reason := "中风险动作，置信达标，进入 L1 人工审批工单" {
    action_meta[input.action_key].max_autonomy == "L1"
    conf_ok_l1
}

route := "L0" { not conf_ok_l1 }
route_reason := "置信过低，仅作 L0 参考建议，不生成工单" { not conf_ok_l1 }

out := {
    "route": route,
    "route_reason": route_reason,
    "meta": action_meta[input.action_key],
    "checks": {
        "is_peak_window": is_peak_window,
        "is_maintain_window": is_maintain_window,
        "is_circuit_tripped": is_circuit_tripped,
        "conf_ok_l2": conf_ok_l2,
        "conf_ok_l1": conf_ok_l1
    }
}