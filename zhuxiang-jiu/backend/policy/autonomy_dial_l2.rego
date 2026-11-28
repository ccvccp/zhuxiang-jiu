# 自治档位拨盘 · L2 档（维护窗口内低风险动作自动执行通道）
#
# 与蓝本《将传统的 Postg...》autonomy_dial_l2.rego（L1772-1965）的对应关系与差异
# ------------------------------------------------------------------
#   蓝本                                     本文件
#   package ops.autonomy（与 L1 版同包冲突）  package ops.autonomy.l2
#   config := {...} 硬编码在 rego 里          读 data.config.*，由 Python 从 ops_config 注入
#   action_meta 抄一份                        来自 data.ops.autonomy.shared（唯一真值）
#   ts_ns := time.parse_ns(input.ts)          改吃 Python 算好的整数 hour_local
#   hour := time.hour(ts_ns)                  （蓝本取的是 UTC 小时，与本地维护窗口错 8h）
#   6 组多条同名 route/route_reason 规则       单条 if/else 决策链
#
# ★ 蓝本 BUG-A 在本档更致命
# L2 版有 6 组同名 complete 规则，交叉命中面比 L1 版大得多。举例：
#   emergency_lock=true + clean_pg_log + conf=88 + 不在维护窗口
#   ⇒ 规则组「紧急锁」给 route="L0"，规则组「中风险降级L1」不命中，但规则组
#     「not conf_ok_l1」也不命中……而 route_reason 的 default 与各支同时可命中。
# 任一组合出现取值冲突，OPA 抛 rego_eval_conflict_error，**紧急锁从「强制 L0」变成
# 「查询报错」**。上游 Python 若把异常当「OPA 不可达」处理会 fail-closed（正确），
# 但若当「重试一次」处理就会在锁定期反复打 OPA。单链 else 从结构上消除该可能。
#
# ★ 蓝本 BUG-C：out 整体 undefined
# 蓝本 out 引用 action_meta[input.action_key]（未注册动作 ⇒ undefined）与
# hour（ts 缺失 ⇒ undefined），任一为 undefined 都会让整个 out 消失，OPA 返回
# {"result": null}，checks 与 route_reason 全丢 —— 调用方连「为什么降级」都拿不到。
# 本文件所有字段都经 shared 层带 default 的视图规则取值，不存在 undefined 路径。
#
# ★ 蓝本 BUG-D：时区事故
# time.hour(time.parse_ns("2026-11-04T02:30:00Z")) = 2，看着对；但生产传的是
# 带 +08:00 的时间戳时，UTC 小时与「维护窗口 02:00-04:00（本地业务口径）」整整错开
# 8 小时 ⇒ 会在业务高峰（本地 10:00）判定为「在维护窗口内」并自动执行 DDL。
# 时区换算属确定性计算，移到 Python 侧（services/pgops_policy_service.py），
# rego 只收整数 hour_local 做区间比较，并把 tz_offset_hours 回显进 out 供审计。
#
# 蓝本五条设计原则（L1766-1770）在本文件的落点
#   ① L2 需满足全部条件才自动执行，任一不满足降 L1  → 决策链第 7 级三重 and
#   ② 熔断状态化，连续失败锁死 L2 强制 L1            → 决策链第 6 级
#   ③ 区分永久黑名单 / 仅 L1 / 支持 L2(low)          → shared.action_meta 的 risk+allow_l2
#   ④ 业务高峰禁止 L2，仅维护窗口允许                → 第 7 级的 time_ok_for_l2
#   ⑤ 所有降级原因返回 Planner，展示在审计与评审报告  → route_reason + out.checks 全量
package ops.autonomy.l2

import rego.v1

ceiling := "L2"

# ================================== 决策链 ==================================
# 前 5 级与 L1 包完全一致（同一份 shared 判定，同一顺序）。第 6 级熔断、第 7 级
# L2 准入是本包独有。default 是最后一级：可进 L2 的动作但条件不齐 ⇒ 降 L1。
default decision := {
	"reason": "动作支持 L2 但条件不齐（置信分未达 L2 门槛 / 不在维护窗口），降级 L1 人工审批",
	"route": "L1",
}

decision := {
	"reason": "策略配置缺失或不完整（emergency_lock/阈值/时间窗/熔断参数任一不可信），fail-closed 上锁为 L0",
	"route": "L0",
} if {
	not data.ops.autonomy.shared.cfg_complete
} else := {
	"reason": "全局紧急锁开启，强制 L0 仅建议",
	"route": "L0",
} if {
	data.ops.autonomy.shared.emergency_lock_on
} else := {
	"reason": "该动作属永久黑名单（risk=black），禁止执行，保持 L0",
	"route": "L0",
} if {
	data.ops.autonomy.shared.is_black_action
} else := {
	"reason": "动作未在策略目录注册，禁止任何自治，保持 L0",
	"route": "L0",
} if {
	not data.ops.autonomy.shared.is_known_action
} else := {
	"reason": sprintf(
		"置信分 %v 未达 L1 门槛 %v，仅作为 L0 参考建议，不生成工单",
		[data.ops.autonomy.shared.confidence_view, data.ops.autonomy.shared.l1_confidence_min],
	),
	"route": "L0",
} if {
	not data.ops.autonomy.shared.conf_ok_l1
} else := {
	"reason": sprintf(
		"近 %v 分钟窗口内连续失败 %v 次已达熔断阈值，L2 自动通道熔断，降级 L1 人工审批",
		[data.ops.autonomy.shared.fail_window_view, data.ops.autonomy.shared.recent_fail_view],
	),
	"route": "L1",
} if {
	data.ops.autonomy.shared.is_circuit_tripped
} else := {
	"reason": sprintf(
		"全部校验通过：risk=low、置信分 %v ≥ L2 门槛 %v、%v、无熔断 ⇒ L2 自动执行",
		[
			data.ops.autonomy.shared.confidence_view,
			data.ops.autonomy.shared.l2_confidence_min,
			data.ops.autonomy.shared.time_ok_reason,
		],
	),
	"route": "L2",
} if {
	data.ops.autonomy.shared.action_support_l2
	data.ops.autonomy.shared.conf_ok_l2
	data.ops.autonomy.shared.time_ok_for_l2
} else := {
	"reason": "中/高风险动作（max_autonomy=L1）或不满足 L2 全部条件，进入人工审批 L1 工单",
	"route": "L1",
}

route := decision.route

route_reason := decision.reason

# ================================== 输出 ==================================
out := {
	"action_key": data.ops.autonomy.shared.echo_action_key,
	"ceiling": ceiling,
	"checks": {
		"action_support_l2": data.ops.autonomy.shared.action_support_l2,
		"cfg_complete": data.ops.autonomy.shared.cfg_complete,
		"conf_ok_l1": data.ops.autonomy.shared.conf_ok_l1,
		"conf_ok_l2": data.ops.autonomy.shared.conf_ok_l2,
		"confidence": data.ops.autonomy.shared.confidence_view,
		"emergency_lock_on": data.ops.autonomy.shared.emergency_lock_on,
		"hour_local": data.ops.autonomy.shared.hour_local,
		"is_black_action": data.ops.autonomy.shared.is_black_action,
		"is_circuit_tripped": data.ops.autonomy.shared.is_circuit_tripped,
		"is_known_action": data.ops.autonomy.shared.is_known_action,
		"is_maintain_window": data.ops.autonomy.shared.is_maintain_window,
		"is_peak_window": data.ops.autonomy.shared.is_peak_window,
		"maintain_override": data.ops.autonomy.shared.maintain_override_view,
		"recent_fail_count": data.ops.autonomy.shared.recent_fail_view,
		"time_ok_for_l2": data.ops.autonomy.shared.time_ok_for_l2,
	},
	"meta": data.ops.autonomy.shared.meta_view,
	"route": route,
	"route_reason": route_reason,
	"tz_offset_hours": data.ops.autonomy.shared.tz_offset_view,
}
