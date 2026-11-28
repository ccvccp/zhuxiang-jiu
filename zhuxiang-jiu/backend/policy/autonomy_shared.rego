# 自治档位拨盘 · 共享判定层（动作元数据 + 配置解析 + 时间窗 + 熔断 + 置信门槛）
#
# 为什么单独抽一个 shared 包，而不是像蓝本那样把 action_meta 抄进每个 .rego：
# 蓝本《将传统的 Postg...》BUG#2（L1722-1724）就是钉钉回调侧自己硬编码了一份
# DANGEROUS_ACTIONS=["drop_table","alter_role","delete_data"]，与 OPA 的 action_meta
# 形成两份黑名单，改一处忘一处 = 漂移。本文件是全仓**唯一**的风险等级/黑名单真值来源，
# Python 侧只能经 data.ops.autonomy.shared.catalog 反查，不得自带名单。
#
# fail-closed 取向（安全硬规则强制项③）：每一个布尔判定都带 default，且 default 一律取
# 「更保守的那一侧」——配置读不到当紧急锁开着、时间不可信当高峰期、失败次数不可信当已熔断、
# 阈值缺失当 101（永不可达）。OPA 不可达时 Python 侧另有第二道 fail-closed（见
# services/pgops_policy_service.py），两层互不依赖。
#
# 语法：rego v1（OPA >= 1.0 默认，本机 .tools/opa/opa.exe = v1.22.0 / Rego Version: v1）。
# v1 与蓝本的 v0 差异：规则体必须带 if，集合用 contains，成员用 in。
package ops.autonomy.shared

import rego.v1

# ================================ 动作元数据（唯一真值） =================================
# risk:        low / medium / high / black
# max_autonomy: 该动作允许到达的最高档位
# allow_l2:    是否可进自动执行通道
#
# 蓝本只有 5 个动作，本表在其基础上补 3 个本仓真实会用到的：
#   create_index_concurrently —— 蓝本风险管控第 5 条要求「强制 CONCURRENTLY + 维护窗口」，
#                                但它会抢业务 IO，属 medium，只能人工审批。
#   drop_index_invalid       —— 蓝本 BUG#6：CREATE INDEX CONCURRENTLY 失败会残留 INVALID
#                                索引且无法事务回滚。清理它是必要动作，但「删除索引永不
#                                自动执行」⇒ risk=high + allow_l2=false，最高只到 L1。
#   alter_role / delete_data —— 蓝本散落在钉钉回调硬编码名单里，此处收编进唯一真值。
action_meta := {
	"vacuum_analyze": {"allow_l2": true, "max_autonomy": "L2", "risk": "low"},
	"clean_pg_log": {"allow_l2": true, "max_autonomy": "L2", "risk": "low"},
	"pg_backup_dump": {"allow_l2": false, "max_autonomy": "L1", "risk": "medium"},
	"essd_modify_iops": {"allow_l2": false, "max_autonomy": "L1", "risk": "medium"},
	"create_index_concurrently": {"allow_l2": false, "max_autonomy": "L1", "risk": "medium"},
	"drop_index_invalid": {"allow_l2": false, "max_autonomy": "L1", "risk": "high"},
	"drop_table": {"allow_l2": false, "max_autonomy": "L0", "risk": "black"},
	"alter_role": {"allow_l2": false, "max_autonomy": "L0", "risk": "black"},
	"delete_data": {"allow_l2": false, "max_autonomy": "L0", "risk": "black"},

	# —— 以下 5 个是 Analyst RULES / Planner PLAYBOOK 的同一份词表。
	# 缺这 5 行 ⇒ is_known_action 恒 false ⇒ Python 侧 risk_of() 恒返回
	# ("black", false) ⇒ Planner 把每一份 Runbook 都判 deny ⇒ L0/L1/L2
	# 三档自治全部死锁（用户裁定①的链路一步都走不动）。
	# risk 与 PLAYBOOK 声明一致（全 low），max_autonomy/allow_l2 与
	# PLAYBOOK 的 ceiling 一致：只有 disk_clean_logs 真会写盘 ⇒ 唯一 L2。
	"disk_clean_logs": {"allow_l2": true, "max_autonomy": "L2", "risk": "low"},
	"disk_usage_review": {"allow_l2": false, "max_autonomy": "L0", "risk": "low"},
	"cache_hit_review": {"allow_l2": false, "max_autonomy": "L0", "risk": "low"},
	"lock_wait_inspect": {"allow_l2": false, "max_autonomy": "L0", "risk": "low"},
	"conn_pressure_review": {"allow_l2": false, "max_autonomy": "L0", "risk": "low"},
}

# Python 侧反查用出口（只读）。想加动作只能改本文件并走人工评审，Agent 不能自己给自己提权。
catalog := action_meta

blacklist contains k if {
	some k
	action_meta[k].risk == "black"
}

# ================================== 配置解析（data.config.*） ==================================
# 蓝本 L1775-1785 把 config 硬编码在 rego 里，改一次阈值就要改策略代码、重新 bundle、
# 重启 OPA。按蓝本自己的改进意见（L2560-2604）改为读 data.config.*，由 Planner 从
# ops_config 表拉取后经 OPA Data API 注入；**拉取失败必须注入 emergency_lock=true**。
# 下面每个字段的 default 是「配置根本没注入」时的第二道兜底。

# 阈值缺失 ⇒ 101，任何置信分都够不到 ⇒ 全压回 L0。
default l1_confidence_min := 101

l1_confidence_min := data.config.l1_confidence_min if {
	is_number(data.config.l1_confidence_min)
}

default l2_confidence_min := 101

l2_confidence_min := data.config.l2_confidence_min if {
	is_number(data.config.l2_confidence_min)
}

# 熔断阈值缺失 ⇒ 0，于是 recent_fail_count < 0 永不成立 ⇒ 恒判已熔断。
default max_consec_fail := 0

max_consec_fail := data.config.max_consec_fail if {
	is_number(data.config.max_consec_fail)
}

# 高峰窗缺失 ⇒ [0,24) 全天算高峰 ⇒ L2 被时间条件挡死。
default peak_hour_start := 0

peak_hour_start := data.config.peak_hour_start if {
	is_number(data.config.peak_hour_start)
}

default peak_hour_end := 24

peak_hour_end := data.config.peak_hour_end if {
	is_number(data.config.peak_hour_end)
}

# 维护窗缺失 ⇒ [-1,-2) 空区间 ⇒ 永远不在维护窗口 ⇒ L2 被挡死。
default maintain_hour_start := -1

maintain_hour_start := data.config.maintain_hour_start if {
	is_number(data.config.maintain_hour_start)
}

default maintain_hour_end := -2

maintain_hour_end := data.config.maintain_hour_end if {
	is_number(data.config.maintain_hour_end)
}

# 配置完整性总闸：任一必需字段缺失/类型不对，就整体判「配置不可信」。
# 这是 cfg_complete=false ⇒ 强制 L0 的唯一入口，比逐字段兜底更容易审计。
default cfg_complete := false

cfg_complete if {
	is_boolean(data.config.emergency_lock)
	is_number(data.config.l1_confidence_min)
	is_number(data.config.l2_confidence_min)
	is_number(data.config.peak_hour_start)
	is_number(data.config.peak_hour_end)
	is_number(data.config.maintain_hour_start)
	is_number(data.config.maintain_hour_end)
	is_number(data.config.max_consec_fail)
}

# 紧急锁：default true。注意这里**不能**写 `emergency_lock_on := data.config.emergency_lock`，
# 因为配置缺失时该赋值本身 undefined，会落回 default true —— 行为正确，但把「锁着」和
# 「读不到配置」两种情况混成同一个值，排障时分不清。故显式分两支。
default emergency_lock_on := true

emergency_lock_on := false if {
	cfg_complete
	data.config.emergency_lock == false
}

emergency_lock_on if {
	cfg_complete
	data.config.emergency_lock == true
}

# ================================== 时间窗 ==================================
# 蓝本用 ts_ns := time.parse_ns(input.ts) + hour := time.hour(ts_ns)（L1827-1828）。
# 两条都是无规则体的 complete rule：input.ts 缺失或畸形时 hour 变 undefined，
# 连带 is_peak_window / is_maintain_window undefined，再连带 L1954 的 out 整体
# undefined —— OPA 返回 {"result": null}，checks 与 reason 全丢。畸形字符串还会让
# time.parse_ns 抛 builtin 错误，整个查询 500。
#
# 改法：小时数由 Python 侧算好后以整数传入（input.hour_local），rego 只做区间比较。
# 两个理由：① 彻底消除 parse 错误面；② 蓝本用 time.hour(ts) 取的是 **UTC** 小时，
# 而「维护窗口 02:00-04:00」是本地业务时间口径，UTC+8 下会整整错开 8 小时——
# 这是能直接导致「业务高峰自动执行 DDL」的事故。时区换算属确定性计算，放 Python 侧
# 并把 tz_offset_hours 一并回显进 out，审计时看得见用的是哪个时区。
default hour_valid := false

hour_valid if {
	is_number(input.hour_local)
	input.hour_local >= 0
	input.hour_local < 24
}

default hour_local := -1

hour_local := input.hour_local if {
	hour_valid
}

_peak_hit if {
	hour_local >= peak_hour_start
	hour_local < peak_hour_end
}

# 时间不可信 ⇒ 当作高峰期（保守侧）。
default is_peak_window := true

is_peak_window := false if {
	hour_valid
	not _peak_hit
}

_maintain_hit if {
	hour_local >= maintain_hour_start
	hour_local < maintain_hour_end
}

# 时间不可信 ⇒ 当作不在维护窗口（保守侧）。
default is_maintain_window := false

is_maintain_window if {
	hour_valid
	_maintain_hit
}

# L2 的时间条件：维护窗口内，或人工显式放行（应急 override）。
# override 会被回显进 out.checks，审计上看得见「这次自动执行是人工放行窗口换来的」。
default time_ok_for_l2 := false

time_ok_for_l2 if {
	is_maintain_window
}

time_ok_for_l2 if {
	input.is_maintain_override == true
}

# 维护窗口人工放行标志的回显。进 out.checks，审计上要能看出「这次自动执行是不是拿人工
# 放行换来的」。default false 而不是 null：这是个布尔开关，缺失与显式 false 后果一致
# （都不放行），不需要像 confidence_view 那样区分「没给」和「给了 0」。
default maintain_override_view := false

maintain_override_view if {
	input.is_maintain_override == true
}

# L2 时间条件的可读理由。**必须写成 if/else 单链**：若写成两条同名 complete 规则
# （override 一支、维护窗口一支），当「人在维护窗口内又勾了 override」时两支同时成立
# 且取值不同 ⇒ rego_eval_conflict_error ⇒ 整个查询报错而不是降级。这正是蓝本
# autonomy_dial_l2.rego 的 BUG-A 形态（6 组多条同名规则交叉命中）。
# 顺序即优先级：override 排在前面，因为它是更强的成因，审计上要先看见。
default time_ok_reason := "时间条件不满足（既不在维护窗口，也无人工放行）"

time_ok_reason := "维护窗口人工 override 放行" if {
	input.is_maintain_override == true
} else := "当前处于维护窗口内" if {
	is_maintain_window
}

# ================================== 熔断 ==================================
# 蓝本 BUG#1（L2111/2116）：统计 SQL 写成 INTERVAL '%s minutes'，占位符落在字符串
# 字面量内部，psycopg2 不做替换 ⇒ query_recent_fail_count 恒失效 ⇒ 熔断形同虚设。
# rego 侧无法修 SQL，但可以做到「失败次数不可信就当已熔断」，把 SQL 失效的后果
# 从「静默放行 L2」翻转成「静默降级 L1」。
default is_circuit_tripped := true

is_circuit_tripped := false if {
	is_number(input.recent_fail_count)
	input.recent_fail_count >= 0
	input.recent_fail_count < max_consec_fail
}

# 失败次数回显。降级理由里要打印实际次数（审计要看「已经连挂几次」），但不能直接引用
# input.recent_fail_count：字段缺失时 is_circuit_tripped 会走 default true 命中熔断分支，
# 而该分支的 sprintf 取值 undefined ⇒ 整条 decision undefined ⇒ out 消失。同 confidence_view。
default recent_fail_view := null

recent_fail_view := input.recent_fail_count if {
	is_number(input.recent_fail_count)
}

# 熔断统计窗口（分钟）回显，只用于文案，不参与任何判定 —— 判定完全由 max_consec_fail
# 与 Python 侧算好的 recent_fail_count 决定。因此它**不进 cfg_complete 的必需字段清单**：
# 缺失只让理由串少一个数字（打印 null），不该把整个自治面锁死。
# 真正的窗口长度由 Planner 侧的统计 SQL 执行（蓝本 BUG#1 的修复点在那边，用
# make_interval(mins => %s) 而不是 INTERVAL '%s minutes'）。
default fail_window_view := null

fail_window_view := data.config.fail_window_minutes if {
	is_number(data.config.fail_window_minutes)
}

# ================================== 动作准入 ==================================
default is_known_action := false

# ★ 键成员判定必须写 object.get(...) != null，**不能**写 `input.action_key in action_meta`。
# rego v1 的 `x in obj` 对 object 是「值成员」语义：{"a": 1} 里 `"a" in m` 为 false、
# `1 in m` 为 true。写成 in 会让 is_known_action 对所有已注册动作恒 false，整条决策链
# 在第 4 级「动作未注册」短路，L1/L2 通道整体瘫痪（方向是过度保守，不会误放行，
# 但理由串会把排障带偏）。opa check 抓不到：input.action_key 在静态期是无类型 any，
# match error 只在把字面量写进被 check 的文件时才暴露。
is_known_action if {
	is_string(input.action_key)
	object.get(action_meta, input.action_key, null) != null
}

default is_black_action := false

is_black_action if {
	is_known_action
	action_meta[input.action_key].risk == "black"
}

# 置信分回显。理由串里要打印实际分值（审计要看「差多少才够」），但**不能直接引用
# input.confidence**：字段缺失时该分支的取值表达式为 undefined，整条 decision 会跟着
# undefined，于是 out 消失 —— 蓝本 BUG-C 的同一形态。default 取 null，sprintf 打印成
# "null"，一眼看出是「Planner 没给置信分」而不是「给了 0 分」。
default confidence_view := null

confidence_view := input.confidence if {
	is_number(input.confidence)
}

default conf_ok_l1 := false

conf_ok_l1 if {
	is_number(input.confidence)
	input.confidence >= l1_confidence_min
}

default conf_ok_l2 := false

conf_ok_l2 if {
	is_number(input.confidence)
	input.confidence >= l2_confidence_min
}

# L2 准入 = 已注册 + allow_l2 + **risk 必须是 low**。
# risk=="low" 这一条是刻意冗余的：即使有人日后把某个 high 动作的 allow_l2 误改成 true，
# 这里仍然拦住。对应蓝本 L1084-1086「black 黑名单动作禁止任何升级；L2 仅限 low 风险」。
default action_support_l2 := false

action_support_l2 if {
	is_known_action
	action_meta[input.action_key].allow_l2 == true
	action_meta[input.action_key].risk == "low"
}

# ================================== 输出辅助 ==================================
# 红线③「关键字段任何路径非空」在 rego 侧的落点：action_key 缺失时回显 "none"，
# 而不是让 out 因为引用 undefined 整体消失。
default echo_action_key := "none"

echo_action_key := input.action_key if {
	is_string(input.action_key)
	input.action_key != ""
}

# 时区偏移回显。同样不能让 out 直接引用 input.tz_offset_hours：字段缺失时整个 out
# 会变 undefined（蓝本 BUG-C 的形态）。这里 default 取 null 而不是 0 —— 0 的含义是
# 「按 UTC 判的」，与「Python 侧没告诉我时区」是两件不同的事，混用会让审计看不出
# 维护窗口到底按哪个时区算的。
default tz_offset_view := null

tz_offset_view := input.tz_offset_hours if {
	is_number(input.tz_offset_hours)
}

# 未注册动作的 meta 视图。蓝本 L1957 直接写 action_meta[input.action_key]，
# 遇到未注册动作会让整个 out 变 undefined（见上）。
default meta_view := {"allow_l2": false, "max_autonomy": "L0", "registered": false, "risk": "unregistered"}

meta_view := object.union(action_meta[input.action_key], {"registered": true}) if {
	is_known_action
}
