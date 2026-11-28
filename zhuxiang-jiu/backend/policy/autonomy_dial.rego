# 自治档位拨盘 · L1 档（人工审批通道）
#
# 与蓝本《将传统的 Postg...》autonomy_dial.rego（L1510-1580）的对应关系与差异
# ------------------------------------------------------------------
#   蓝本                                  本文件
#   package ops.autonomy                  package ops.autonomy.l1
#   action_meta 抄一份                    全部来自 data.ops.autonomy.shared（唯一真值）
#   peak_window[ts] / maintenance_window  删除（蓝本这两条是从未被路由引用的死代码，
#   [ts] 两条带参 partial set              见蓝本 BUG-B）
#   多条同名 route := "L0"/"L1" 规则      单条 if/else 决策链（见下）
#   time.parse_ns(input.ts)               不吃 ts，改吃 Python 侧算好的整数 hour_local
#
# ★ 为什么必须换成 if/else 单链（蓝本 BUG-A，安全开关失效）
# 蓝本用「多条同名 complete 规则」表达优先级：route := "L0" {紧急锁} 与
# route := "L1" {中风险且置信达标} 同时命中且取值不同时，rego 抛
# rego_eval_conflict_error。实测可触发的组合：emergency_lock=true + clean_pg_log
# conf=88 不在维护窗口 ⇒ 一支给 L0、一支给 L1 ⇒ 冲突。
# 后果是**紧急锁开启时不是「强制 L0」，而是「整个查询报错」** —— 恰恰是安全开关
# 最该生效的时刻失效。route_reason 同理（drop_table + conf<70 时两支给出不同字符串）。
# 单链 else 结构上不可能出现两个分支同时成立，且 route 与 reason 出自同一分支，
# 永不会漂移成「理由是紧急锁、档位却是 L1」。
#
# ★ 为什么单独一个 l1 包
# 蓝本两个 .rego 同为 package ops.autonomy，同包同名 route 无法同时加载，只能二选一
# 部署。拆包后本包**在代码结构上不可能返回 "L2"** —— 档位天花板由代码结构保证，
# 而不是由某个配置项保证。这正是「Agent 不能自己给自己提权」（蓝本 L783）的落地形态：
# 想开 L2 只能部署 autonomy_dial_l2.rego 并走人工评审，改配置改不出来。
#
# L1 与 L2 的策略差异：L1 不拦业务高峰窗口。理由是人工审批本身就是闸门——审批人
# 看得见当前是不是高峰，由人决定要不要执行；自动通道没有人这一环，才必须由策略硬拦。
# 但 is_peak_window 仍如实算出来放进 checks，工单页面直接展示。
package ops.autonomy.l1

import rego.v1

# 本包的档位天花板，写死。任何分支都不得返回高于此值的档位。
ceiling := "L1"

# ================================== 决策链 ==================================
# 顺序即优先级，自上而下第一个命中的分支胜出。default 是最后一级（置信不足）。
default decision := {
	"reason": "置信分不足或未注册动作，仅作为 L0 参考建议，不生成工单",
	"route": "L0",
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
	"reason": "校验通过，进入人工审批 L1 工单（执行需人工点确认）",
	"route": "L1",
}

route := decision.route

route_reason := decision.reason

# ================================== 输出 ==================================
# out 在任何输入下都必须有定义（蓝本 BUG-C：ts 缺失会让整个 out 变 undefined，
# OPA 返回 {"result": null}，checks 与 reason 全丢）。这里靠 shared 层每个布尔判定
# 都带 default + meta_view/echo_action_key 兜底来保证：不存在「引用 undefined 字段」
# 的路径。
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
		"time_ok_for_l2": data.ops.autonomy.shared.time_ok_for_l2,
	},
	"meta": data.ops.autonomy.shared.meta_view,
	"route": route,
	"route_reason": route_reason,
	"tz_offset_hours": data.ops.autonomy.shared.tz_offset_view,
}
