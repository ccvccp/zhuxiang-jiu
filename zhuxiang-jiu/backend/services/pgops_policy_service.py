"""PG 运维自治回路 · 策略引擎(OPA 客户端 + 双层 fail-closed 上锁)

职责边界
------------------------------------------------------------------
    rego 负责「判」(policy/autonomy_*.rego, 风险等级与黑名单的唯一真值),
    本模块负责「把判的条件凑齐、把判的结果收住」。三件事:
      ① 把 ops_config 的 8 个旋钮拉出来, 注入 OPA 的 `data.config.*`;
      ② 把时区/小时数/熔断次数在 Python 侧算成整数与可信数值再送进 rego;
      ③ 对 OPA 的一切异常(不可达/超时/返回 null/返回未知档位)一律**上锁为 L0**,
         并在 Python 侧再过一道闸 —— rego 里的 default 是第一道, 这里是第二道,
         两道互不依赖(任一道单独失效都不会放行 L2)。

为什么 Python 侧算小时数, 而不是让 rego 解析时间戳
------------------------------------------------------------------
    蓝本《将传统的 Postg...》用 `time.hour(time.parse_ns(input.ts))`(L1827-1828):
      - `time.hour` 取的是 **UTC** 小时, 而「维护窗口 02:00-04:00」是本地业务口径,
        UTC+8 下整整错开 8 小时 ⇒ 会在本地 10:00(业务高峰)判成「在维护窗口内」并
        自动执行 DDL。这不是理论风险, 是蓝本 BUG-D 的事故形态。
      - `input.ts` 缺失或畸形时 `time.parse_ns` 直接抛 builtin 错误, 整个查询 500,
        连「为什么降级」都拿不到(蓝本 BUG-C)。
    时区换算属确定性计算, 放 Python 侧算完只送一个整数 `hour_local` 进 rego,
    并把 `tz_offset_hours` 回显进决策结果 —— 审计时看得见这次是按哪个时区判的。

两种引擎: 为什么保留子进程 `opa eval` 而不只做 HTTP
------------------------------------------------------------------
    用户裁定②是「装 OPA 二进制 + 真 rego, Python 侧调用」。两种形态都实现:
      http   POST {PGOPS_OPA_URL}/v1/data/ops/autonomy/<pkg>/out, 配置经
             PUT /v1/data/config 注入。适合常驻 OPA server(生产形态)。
      eval   `opa eval -d policy -d <临时配置.json> -f json -I <query>`, 配置与
             输入都走文件/stdin, 每次调用自包含。适合无常驻进程(本机现状)。
    默认 `auto`: 先试 http, 不可达自动落 eval。两条路都不通 ⇒ 上锁 L0。
    子进程一律参数列表形式且 `shell=False`(安全硬规则③), 命令行里不出现任何
    业务数据(输入走 stdin, 配置走临时文件), 因此进程列表里也看不到敏感内容。

本机依赖现状(实测)
------------------------------------------------------------------
    `requests` 未安装 ⇒ HTTP 客户端用标准库 `urllib.request`, 零第三方依赖。
    OPA v1.22.0 二进制在 `D:\\网站架构设计\\.tools\\opa\\opa.exe`
    (= `pgops_store_service.home()/.tools/opa/opa.exe`), 不在 backend 目录下,
    因此路径一律由 `store.home()` 推导, 不写死盘符(安全硬规则②的同源要求:
    代码里不出现环境相关的绝对路径)。

fail-closed 的具体落点(硬规则强制项③)
------------------------------------------------------------------
    OPA 二进制缺失 / HTTP 连不上 / 超时 / 返回码非 0 / 返回 JSON 无法解析 /
    `result` 为空或 null / route 不在 {L0,L1,L2} / 请求的 ceiling 与 rego 回显
    的 ceiling 不一致 / ops_config 拉取异常 / emergency_lock 非 False /
    mode 配成无法识别的值 ⇒ **全部判 L0**, 且 `ok=False` + `locked=True`,
    以 verdict="incorrect" 落 store_ledger。绝不"重试几次看看"、绝不放行。

红线对齐
------------------------------------------------------------------
    ① 慢 SQL 原文、DSN、OPA 的 URL 凭据一律不进决策输入也不出 status():
       URL 只回显 scheme+host+port(`_mask_url`), 输入文档只含 action_key /
       置信分 / 小时数 / 失败次数四类标量。
    ② 不允许静默失败: 每次降级都进 store_ledger(scope=action_key), 观测面可查。
    ③ 关键字段任何路径非空: 返回结构固定 15 个键, route 恒为 "L0"/"L1"/"L2"
       之一, 未知动作的 action_key 回显 "none"(与 rego 的 echo_action_key 同口径),
       reason 恒为非空中文串。
"""

import contextlib
import json
import logging
import math
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ 环境变量
_ENV_OPA_BIN = "PGOPS_OPA_BIN"
_ENV_OPA_URL = "PGOPS_OPA_URL"
_ENV_OPA_MODE = "PGOPS_OPA_MODE"
_ENV_OPA_TIMEOUT = "PGOPS_OPA_TIMEOUT_SECONDS"
_ENV_TZ_OFFSET = "PGOPS_TZ_OFFSET_HOURS"
_ENV_POLICY_DIR = "PGOPS_POLICY_DIR"

#: OPA 二进制在仓内的相对位置(store.home() 之下, 与 backend 目录同级)。
OPA_RELPATH = (".tools", "opa", "opa.exe")
#: 策略目录在 backend 之下(与本文件同级目录的兄弟目录)。
POLICY_DIRNAME = "policy"

# ------------------------------------------------------------------ 引擎与档位
MODE_AUTO = "auto"
MODE_HTTP = "http"
MODE_EVAL = "eval"
MODE_OFF = "off"          # 显式停用策略引擎 ⇒ 恒定上锁 L0(用于验证 fail-closed)
MODES = (MODE_AUTO, MODE_HTTP, MODE_EVAL, MODE_OFF)

ENGINE_NONE = "none"
ENGINE_HTTP = "http"
ENGINE_EVAL = "eval"
ENGINE_LOCKED = "locked"  # 未触达任何引擎就已被上锁(配置不可信/紧急锁/mode=off)

L0 = "L0"
L1 = "L1"
L2 = "L2"
ROUTES = (L0, L1, L2)
#: 档位偏序, 用于"只能降不能升"的钳制比较。
RANK = {L0: 0, L1: 1, L2: 2}

# ------------------------------------------------------------------ 策略包与查询
PKG_L1 = "ops.autonomy.l1"
PKG_L2 = "ops.autonomy.l2"
PKG_SHARED = "ops.autonomy.shared"
QUERY_CATALOG = f"{PKG_SHARED}.catalog"
QUERY_BLACKLIST = f"{PKG_SHARED}.blacklist"
#: ceiling → 该 ceiling 下唯一可查的包。L0 不是包而是"不查", 见 evaluate()。
CEILING_PACKAGE = {L1: PKG_L1, L2: PKG_L2}

# ------------------------------------------------------------------ ledger 事件
EVENT_POLICY = "policy"        # 正常决策留痕(仅 L2 与降级会写, 避免刷屏)
EVENT_POLICY_DENY = "policy_deny"   # 黑名单/紧急锁/未注册动作被拦下
EVENT_OPA = "opa"              # OPA 不可达或返回不可信 ⇒ verdict=incorrect

DEFAULT_TIMEOUT = 10.0
MIN_TIMEOUT = 0.5
MAX_TIMEOUT = 120.0
DEFAULT_TZ_OFFSET = 8.0        # Asia/Shanghai; 可被 PGOPS_TZ_OFFSET_HOURS 覆盖
MIN_TZ_OFFSET = -14.0
MAX_TZ_OFFSET = 14.0
MAX_REASON = 400
MAX_OPA_OUTPUT = 4000          # 截断子进程 stdout/stderr 进日志与 ledger 的长度
UNKNOWN_ACTION_KEY = "none"
MAX_CATALOG_ACTIONS = 200
#: 熔断统计窗口(分钟)。**本模块是它的唯一真值**: 既用它调 `store.recent_fail_count`
#: 取真实计数, 又把它注入 `data.config.fail_window_minutes` 供 rego 的理由串回显。
#: 分成两处定义就会重演蓝本 BUG#2(两份黑名单改一处忘一处)—— 这里改的是窗口,
#: 症状会是"理由说 30 分钟内失败 3 次, 实际统计的是 60 分钟"。
FAIL_WINDOW_MINUTES = 30

#: evaluate() 返回结构的固定键集(红线③: 任何路径都不缺键)。
RESULT_KEYS = (
    "action_key", "ceiling_requested", "ceiling_effective", "checks", "degraded",
    "elapsed_ms", "engine", "hour_local", "locked", "meta", "mode", "ok", "route",
    "route_reason", "tz_offset_hours",
)

_DEFAULT_CHECKS: dict = {
    "action_support_l2": False,
    "cfg_complete": False,
    "conf_ok_l1": False,
    "conf_ok_l2": False,
    "confidence": None,
    "emergency_lock_on": True,
    "hour_local": -1,
    "is_black_action": False,
    "is_circuit_tripped": True,
    "is_known_action": False,
    "is_maintain_window": False,
    "is_peak_window": True,
    "maintain_override": False,
    "recent_fail_count": None,
    "time_ok_for_l2": False,
}

# OPA 不可达/返回不可信时的统一理由。写成模块级常量是为了让测试能逐字比对,
# 而不是各自抄一份中文串(蓝本 BUG#2 的漂移教训)。
REASON_OPA_UNREACHABLE = "OPA 策略引擎不可达(二进制缺失或连接失败), fail-closed 上锁为 L0 仅建议"
REASON_OPA_BAD_RESULT = "OPA 返回结果缺失或不可解析(result 为空/null/档位未知), fail-closed 上锁为 L0 仅建议"
REASON_CFG_UNTRUSTED = "策略配置不可信(ops_config 拉取失败或 emergency_lock 非 false), fail-closed 上锁为 L0 仅建议"
REASON_MODE_OFF = "策略引擎已显式停用(PGOPS_OPA_MODE=off), 恒定 L0 仅建议"
REASON_CEILING_UNKNOWN = "请求的档位天花板非法(只接受 L1/L2), fail-closed 上锁为 L0 仅建议"
REASON_CEILING_MISMATCH = "OPA 回显的档位天花板与请求不一致(疑似策略包被替换), fail-closed 上锁为 L0 仅建议"
REASON_ROUTE_UNKNOWN = "OPA 返回的 route 不在 {L0,L1,L2} 内, fail-closed 上锁为 L0 仅建议"
REASON_L0_SUGGEST = "策略引擎判为 L0: 仅作为参考建议, 不生成工单、不执行"


# ============================================================== 路径与时区
def policy_dir() -> Path:
    """策略目录(rego 所在处)。`PGOPS_POLICY_DIR` 可覆盖, 缺省 backend/policy。"""
    raw = (os.environ.get(_ENV_POLICY_DIR) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / POLICY_DIRNAME


def opa_binary() -> Path | None:
    """OPA 可执行文件路径; 找不到返回 None(交由上层 fail-closed)。

    优先级: `PGOPS_OPA_BIN` → `store.home()/.tools/opa/opa.exe` → PATH 上的 `opa`。
    最后一档只回名字不回路径: 是否存在交给 subprocess 自己报错, 避免在这里
    遍历系统目录(既慢又会在只读沙箱里制造噪音)。
    """
    raw = (os.environ.get(_ENV_OPA_BIN) or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_file() else None
    bundled = store.home().joinpath(*OPA_RELPATH)
    if bundled.is_file():
        return bundled
    return None


def opa_command_name() -> str:
    """子进程用的可执行名: 有 bundled/env 路径就用绝对路径, 否则退回 PATH 上的 opa。"""
    found = opa_binary()
    return str(found) if found else "opa"


def timeout_seconds() -> float:
    """OPA 单次调用超时(秒)。不可解析/越界一律回落默认值, 但记进 degraded。"""
    raw = (os.environ.get(_ENV_OPA_TIMEOUT) or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, v))


def tz_offset_hours() -> float:
    """本地时区相对 UTC 的偏移小时数(默认 +8)。

    为什么是浮点: 存在 +5:30 / +9:30 这类半小时时区, 用 int 会把它们算错,
    而"算错时区"正是本模块要消灭的蓝本 BUG-D。越界(±14 之外)或不可解析
    ⇒ 回落默认 +8, 由调用方记 degraded(不静默: status() 会回显实际取值)。
    """
    raw = (os.environ.get(_ENV_TZ_OFFSET) or "").strip()
    if not raw:
        return DEFAULT_TZ_OFFSET
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TZ_OFFSET
    if not MIN_TZ_OFFSET <= v <= MAX_TZ_OFFSET:
        return DEFAULT_TZ_OFFSET
    return v


def local_now(now: datetime | None = None) -> datetime:
    """把 UTC 时刻按 `tz_offset_hours()` 平移成"本地业务时间"(仍是 naive 表示)。

    入参可带 tzinfo(统一先转 UTC 再平移), 也可传 naive(视为已是 UTC) ——
    后者是为了让测试能钉死小时数而不必构造 tz 对象。
    """
    base = now if now is not None else datetime.now(UTC)
    if base.tzinfo is not None:
        base = base.astimezone(UTC)
    return base.replace(tzinfo=None) + timedelta(hours=tz_offset_hours())


def hour_local(now: datetime | None = None) -> int:
    """本地小时数 [0,24)。rego 只做区间比较, 不碰时间解析。"""
    return local_now(now).hour


# ============================================================== 运行模式
def configured_mode() -> tuple[str, list[str]]:
    """解析 `PGOPS_OPA_MODE`。返回 (mode, degraded)。

    无法识别的取值**不**回落到 auto, 而是回落到 off(恒定 L0): 配置写错时
    该保守而不是该自作聪明地开启自动执行通道(硬规则强制项③)。
    """
    raw = (os.environ.get(_ENV_OPA_MODE) or "").strip().lower()
    if not raw:
        return MODE_AUTO, []
    if raw in MODES:
        return raw, []
    return MODE_OFF, [f"无法识别的 PGOPS_OPA_MODE={raw!r}, 按 off 处理(恒定 L0)"]


def opa_url() -> str:
    """OPA server 基址(仅 http/https)。非法或未配 ⇒ 空串。

    刻意不接受 file:// 等其它 scheme: `urlopen` 对 file:// 会读本地文件,
    一个可被环境变量控制的 scheme 就等于一条本地文件读取通道(路径穿越的变体)。
    """
    raw = (os.environ.get(_ENV_OPA_URL) or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def mask_url(url: str) -> str:
    """把 URL 脱敏成 scheme+host+port(丢掉 user:pass 与 path)后进 status/ledger。

    硬规则①(日志脱敏)与⑩(不外泄内部细节)的落点: OPA 地址可能带 basic auth,
    原样写进观测面就等于把凭据公示。
    """
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "invalid-url"
    host = parts.hostname or ""
    if not host:
        return f"{parts.scheme}://"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


# ============================================================== 配置注入
#: 上锁成因。**必须区分**: 紧急锁是人主动拉的安全闸(判"正确"), 配置不可信是
#: 系统故障(判"不正确"), 两者都锁到 L0, 但审计语义完全不同 —— 混成一个值
#: 就会重演 shared.rego 里刻意避免的「把'锁着'和'读不到配置'混为一谈」。
LOCK_NONE = ""
LOCK_EMERGENCY = "emergency_lock"
LOCK_CFG_UNTRUSTED = "config_untrusted"
LOCK_MODE_OFF = "mode_off"
LOCK_OPA_DOWN = "opa_unreachable"
LOCK_BAD_RESULT = "bad_result"
LOCK_CEILING = "ceiling_violation"
#: 判"不正确"(而非"正确")的上锁成因 ⇒ ledger verdict=incorrect。
INCORRECT_LOCKS = (LOCK_CFG_UNTRUSTED, LOCK_MODE_OFF, LOCK_OPA_DOWN,
                   LOCK_BAD_RESULT, LOCK_CEILING)
REASON_EMERGENCY_LOCK = "全局紧急锁开启(emergency_lock≠false), 强制 L0 仅建议"
REASON_CEILING_VIOLATED = "OPA 返回的 route 高于该策略包的档位天花板(疑似策略被替换), fail-closed 上锁为 L0"


def build_config() -> tuple[dict, list[str], bool, str]:
    """从 ops_config 拉 8 个旋钮, 组装成 OPA `data.config.*` 的内容。

    返回 (config, degraded, locked, lock_reason):
      - 拉取抛异常 ⇒ 只注入 `{"emergency_lock": true}`。rego 的 `cfg_complete`
        会因其余必需字段缺失而判 false ⇒ 全档压回 L0。这是"注入侧"的 fail-closed,
        与"OPA 不可达"的 fail-closed 互为独立两道闸。
      - locked=True 表示 Python 侧第二道闸也会把结果钳到 L0(即使 OPA 说 L2),
        且**不再去问 OPA** —— 锁定期反复打 OPA 只会放大故障面(见 autonomy_dial_l2
        .rego 头部对蓝本 BUG-A 的分析)。
    """
    degraded: list[str] = []
    try:
        cfg = store.policy_config()
    except Exception as exc:  # 配置层任何异常都必须转成上锁, 不做异常类型细分
        logger.warning("策略配置拉取失败: %s", exc.__class__.__name__)
        return ({"emergency_lock": True},
                [f"ops_config 拉取失败({exc.__class__.__name__})"], True, LOCK_CFG_UNTRUSTED)

    for item in cfg.get("degraded") or []:
        # store 侧 degraded 是**字符串列表**(形如 "l2_confidence_min_missing=>default(80)"),
        # 不是 dict —— 按 dict 取键会在配置恰好不完整的时刻抛 TypeError, 而那正是
        # 最需要这条路径给出结论的时刻。
        degraded.append(f"config.{item}")

    config = dict(cfg.get("config") or {})
    # 窗口长度由本模块单点定义(见 FAIL_WINDOW_MINUTES): rego 侧只把它回显进理由串,
    # 不参与决策。放在 complete 判定之前 ⇒ 配置不可信时理由串里仍能看到窗口值。
    config["fail_window_minutes"] = FAIL_WINDOW_MINUTES
    if not cfg.get("complete"):
        degraded.append("policy_config.complete=False")
        return config, degraded, True, LOCK_CFG_UNTRUSTED
    if config.get("emergency_lock") is not False:
        return config, degraded, True, LOCK_EMERGENCY
    return config, degraded, False, LOCK_NONE


# ============================================================== 引擎一: opa eval 子进程
def _parse_opa_eval(stdout: str) -> tuple[object | None, bool]:
    """解析 `opa eval -f json` 的输出。返回 (value, ok)。

    `-f json` 的形态是 `{"result":[{"expressions":[{"value": <真值>}]}]}`。
    三层任一层缺失都判 ok=False: 蓝本 BUG-C 的教训是"OPA 返回 result:null 时
    上游把 None 当'没有意见'继续跑", 于是 checks 与 reason 全丢却无人察觉。
    """
    try:
        doc = json.loads(stdout or "")
    except (TypeError, ValueError):
        return None, False
    if not isinstance(doc, dict):
        return None, False
    results = doc.get("result")
    if not isinstance(results, list) or not results:
        return None, False
    first = next(iter(results))
    if not isinstance(first, dict):
        return None, False
    expressions = first.get("expressions")
    if not isinstance(expressions, list) or not expressions:
        return None, False
    expr = next(iter(expressions))
    if not isinstance(expr, dict) or "value" not in expr:
        return None, False
    return expr["value"], True


def _eval_query(query: str, input_doc: dict, config: dict | None) -> tuple[object | None, bool, str]:
    """跑一次 `opa eval`。返回 (value, ok, note)。

    安全硬规则③: 参数列表形式 + shell=False。业务数据(输入文档)走 stdin,
    配置走临时文件, **命令行上只有策略路径与查询名** ⇒ 进程列表里看不到任何
    业务内容, 也不会因为 action_key 里带空格/引号而被 shell 二次解释。
    """
    pdir = policy_dir()
    if not pdir.is_dir():
        return None, False, f"策略目录不存在: {pdir.name}"
    rego_files = sorted(p.name for p in pdir.glob("*.rego"))
    if not rego_files:
        return None, False, "策略目录内没有 .rego 文件"

    limit = timeout_seconds()
    payload = json.dumps(input_doc, ensure_ascii=False)
    with tempfile.TemporaryDirectory(prefix="pgops-opa-") as tmp:
        data_args: list[str] = ["-d", str(pdir)]
        if config is not None:
            # data.json 放在策略目录之外的临时目录, 经 -d 显式加载 ⇒ 注入的
            # data.config.* 与 rego 源码物理隔离, 改配置不需要动策略文件。
            # 注意是"追加第二个 -d", 不是往列表中间插片段: 位置算错会让 opa 把
            # cfg_path 当成位置参数(即查询串), 报 "specify at most one query argument"。
            cfg_path = Path(tmp) / "data.json"
            cfg_path.write_text(json.dumps({"config": config}, ensure_ascii=False),
                                encoding="utf-8")
            data_args += ["-d", str(cfg_path)]
        # 查询串必须带 `data.` 前缀(HTTP 侧则相反: 前缀已体现在 `/v1/data/` 路径里,
        # 故本模块内部一律用无前缀的点号串作规范形, 只在这里补前缀)。漏写时 OPA 把
        # `ops` 当未绑定的局部变量, 报 rego_unsafe_var_error("var ops is unsafe") ——
        # 症状看着像策略写错, 实际只是查询串少了前缀。
        cmd = [opa_command_name(), "eval", *data_args, "-f", "json", "-I", f"data.{query}"]
        try:
            proc = subprocess.run(cmd, input=payload, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=limit)
        except FileNotFoundError:
            return None, False, "OPA 二进制不存在(PGOPS_OPA_BIN 与仓内 .tools/opa 均未命中)"
        except subprocess.TimeoutExpired:
            return None, False, f"opa eval 超时({limit}s)"
        except OSError as exc:
            return None, False, f"opa eval 启动失败({exc.__class__.__name__})"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:MAX_REASON]
        return None, False, f"opa eval 退出码={proc.returncode}: {detail}"
    value, ok = _parse_opa_eval(proc.stdout)
    if not ok:
        tail = (proc.stdout or "").strip()[:MAX_REASON]
        return None, False, f"opa eval 输出不可解析: {tail}"
    return value, True, f"eval({len(rego_files)} rego)"


# ============================================================== 引擎二: OPA HTTP
def _http_json(url: str, payload: dict | None, method: str) -> tuple[dict | None, str]:
    """一次 OPA REST 调用。返回 (json_body, note); note 非空即失败。

    只用标准库 urllib(requests 本机未安装)。https 保持默认证书校验,
    **绝不**为了"连通"关掉 TLS 校验(安全硬规则⑨)。
    """
    body = b"{}" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method,
                                headers={"Content-Type": "application/json"})
    limit = timeout_seconds()
    try:
        # scheme 已在 opa_url() 白名单内限定为 http/https, file:// 等一律拒绝
        with urllib.request.urlopen(req, timeout=limit) as resp:
            raw = resp.read(MAX_OPA_OUTPUT * 4)
            status_code = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        return None, f"OPA HTTP {exc.code} @ {mask_url(url)}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, f"OPA 连接失败({exc.__class__.__name__}) @ {mask_url(url)}"
    if status_code != 200:
        return None, f"OPA HTTP {status_code} @ {mask_url(url)}"
    try:
        doc = json.loads(raw.decode("utf-8", errors="replace"))
    except (UnicodeDecodeError, ValueError):
        return None, f"OPA 响应非 JSON @ {mask_url(url)}"
    if not isinstance(doc, dict):
        return None, f"OPA 响应结构异常 @ {mask_url(url)}"
    return doc, ""


def _http_query(query: str, input_doc: dict, config: dict | None) -> tuple[object | None, bool, str]:
    """经 HTTP Data API 求值。返回 (value, ok, note)。

    路径由 query 的点号转斜杠: `ops.autonomy.l2.out` → `/v1/data/ops/autonomy/l2/out`。
    配置注入走 `PUT /v1/data/config`(整体替换 data.config) —— 只在需要求值决策时
    推一次, 查 catalog 这类纯数据不推(避免无谓写 OPA)。
    """
    base = opa_url()
    if not base:
        return None, False, "未配置 PGOPS_OPA_URL(或 scheme 非 http/https)"
    if config is not None:
        _, note = _http_json(f"{base}/v1/data/config", config, "PUT")
        if note:
            return None, False, f"配置注入失败: {note}"
    path = "/".join(part for part in query.split(".") if part)
    doc, note = _http_json(f"{base}/v1/data/{path}", {"input": input_doc}, "POST")
    if note:
        return None, False, note
    if doc is None or "result" not in doc:
        # OPA 对未加载的策略返回 200 + {}(没有 result 键) —— 这正是"策略没加载"
        # 与"策略判为空"必须区分开的地方: 一律当不可达处理, 不放行。
        return None, False, f"OPA 未返回 result(策略可能未加载) @ {mask_url(base)}"
    value = doc["result"]
    if value is None:
        return None, False, f"OPA result=null @ {mask_url(base)}"
    return value, True, f"http({mask_url(base)})"


def _query(query: str, input_doc: dict, config: dict | None,
           mode: str) -> tuple[object | None, str, list[str]]:
    """按 mode 选引擎求值。返回 (value, engine, notes)。

    auto: 先 http(若配了 URL)再 eval; 显式 mode 只走那一条, **不静默改道** ——
    运维明确说了"只用 http"却偷偷退回子进程, 会让"OPA server 挂了"这件事
    从观测面上消失(红线②)。
    """
    notes: list[str] = []
    engines: list[str] = []
    if mode == MODE_HTTP:
        engines = [ENGINE_HTTP]
    elif mode == MODE_EVAL:
        engines = [ENGINE_EVAL]
    elif mode == MODE_AUTO:
        engines = [ENGINE_HTTP] if opa_url() else []
        engines.append(ENGINE_EVAL)
    for engine in engines:
        if engine == ENGINE_HTTP:
            value, ok, note = _http_query(query, input_doc, config)
        else:
            value, ok, note = _eval_query(query, input_doc, config)
        if ok:
            # 成功时引擎给的是**信息**(形如 "eval(3 rego)" / "http(host)"), 不是
            # 降级成因。若把它也塞进 notes, 上层 `degraded.extend(notes)` 就会在
            # 一切正常的决策里报一条假故障 —— 观测面天天喊狼来了, 真降级反而被
            # 淹没(红线②要的是"降级可见", 不是"什么都可见")。engine 字段已单独
            # 回显走了哪条路, 信息不丢。
            return value, engine, notes
        notes.append(note)
    return None, ENGINE_NONE, notes


# ============================================================== 归一化与兜底
#: 动作元数据的保守兜底。键集与 shared.rego 的 `default meta_view` 对齐(含
#: `registered`), 但 risk 取 "black" 而不是 rego 的 "unregistered": 走到这个
#: 常量说明**根本没能问到 OPA**, 此时把未知动作按最高风险处理才是 fail-closed;
#: 而且 `risk_of` 只认 RISKS 四个值, 多一个名字等于给每个调用方都塞一条特例分支。
META_UNKNOWN: dict = {"allow_l2": False, "max_autonomy": L0,
                      "registered": False, "risk": "black"}
#: 风险等级全集(与 shared.rego 的 action_meta.risk 同口径)。
RISKS = ("low", "medium", "high", "black")
#: status() 回显的旋钮清单 = store 侧播种的 8 个 + 本模块单点定义的窗口。
#: 窗口不在 store 的 _INT_KEYS 里(它不是可调旋钮而是代码常量), 但必须回显:
#: 审计要能看见"熔断统计的是最近多少分钟"。
CONFIG_KNOBS = ("emergency_lock", "l1_confidence_min", "l2_confidence_min",
                "peak_hour_start", "peak_hour_end", "maintain_hour_start",
                "maintain_hour_end", "max_consec_fail", "fail_window_minutes")

_UNPARSEABLE_FAILS = "recent_fail_count 不可解析({}), 按 -1 送 rego ⇒ 判已熔断"


def _norm_action_key(obj: object) -> str:
    """动作键归一: strip + 截 64。非字符串/空串 ⇒ "none"(与 rego 的
    `echo_action_key` 同口径, 于是"没给动作"和"给了空串"在台账里长一个样)。"""
    raw = obj.strip() if isinstance(obj, str) else ""
    return raw[:64] if raw else UNKNOWN_ACTION_KEY


def _norm_ceiling(obj: object) -> tuple[str, bool]:
    """档位天花板归一。返回 (ceiling, ok)。

    ok=False 时 ceiling 恒为 L0 —— 调用方**不能**只看 ceiling 就放行, 必须同时
    看 ok。这是刻意的双返回值: 单返回 L0 会把"请求非法"与"请求就是 L0"混成
    一件事, 而前者是故障(判 incorrect), 后者是人的保守选择(判 correct)。
    """
    text = obj.strip().upper() if isinstance(obj, str) else ""
    if text == L0:
        return L0, True
    if text in CEILING_PACKAGE:
        return text, True
    return L0, False


def _norm_confidence(obj: object) -> tuple[float | None, str]:
    """置信分归一。返回 (confidence, degraded_note)。

    不可信一律给 **None 而不是 0**: rego 的 `conf_ok_l1` 要求 `is_number(input
    .confidence)`, None 序列化后是 JSON null ⇒ 门槛判 false(压回 L0), 而
    `confidence_view` 会打印 "null"。打印 0 则会让排障的人以为"Analyst 给了
    0 分", 那是另一件事(蓝本 shared.rego 头部对 confidence_view 的同款分析)。
    bool 显式排除: Python 里 True == 1, 不排除就会把 `confidence=True` 当 1 分。
    """
    if obj is None or isinstance(obj, bool):
        return None, ""
    try:
        v = float(obj)
    except (TypeError, ValueError):
        return None, f"confidence 不可解析({obj.__class__.__name__}), 按未给处理"
    if not math.isfinite(v):
        return None, f"confidence 非有限值({v!r}), 按未给处理"
    if not 0.0 <= v <= 100.0:
        clamped = max(0.0, min(100.0, v))
        return clamped, f"confidence={v} 越界, 夹到 {clamped}"
    return v, ""


def _norm_hour(hour: object, now: datetime | None, notes: list[str]) -> int:
    """小时数归一到 [0,24)。不可信就用本地时钟重算, 并往 notes 里留一句成因。

    为什么允许显式传入: 测试要能钉死小时数, 复盘要能回放历史时刻。但显式值
    同样过区间校验 —— 传 99 进来虽然会让 `is_peak_window` 走 default(判高峰期,
    方向保守), 却会让理由串打印出一个不存在的小时数, 排障时被带偏。
    """
    if hour is None:
        return hour_local(now)
    fallback = hour_local(now)
    if isinstance(hour, bool):
        notes.append(f"hour={hour!r} 非数值, 改用本地时钟 {fallback}")
        return fallback
    try:
        v = int(hour)
    except (TypeError, ValueError, OverflowError):
        notes.append(f"hour={str(hour)[:16]!r} 不可解析, 改用本地时钟 {fallback}")
        return fallback
    if not 0 <= v < 24:
        notes.append(f"hour={v} 越界(须 0..23), 改用本地时钟 {fallback}")
        return fallback
    return v


def _recent_fails(explicit: object, window: int, action_key: str) -> tuple[int, str]:
    """窗口内 `execute/incorrect` 的失败次数。返回 (count, degraded_note)。

    一切不确定都返回 **-1**: rego 的 `is_circuit_tripped` 对 -1 落回 default true
    (判已熔断), 于是"数不出来"的后果是压回 L1 而不是放行 L2。这是蓝本 BUG#1
    (`INTERVAL '%s minutes'` 占位符落在字符串字面量内 ⇒ psycopg2 不替换 ⇒
    统计恒失效 ⇒ 熔断形同虚设)的第二道兜底: SQL 在 store 侧修, 这里保证
    "修坏了也只是更保守"。
    """
    if explicit is not None and not isinstance(explicit, bool):
        try:
            return max(-1, int(explicit)), ""
        except (TypeError, ValueError, OverflowError):
            return -1, _UNPARSEABLE_FAILS.format(explicit.__class__.__name__)
    try:
        res = store.recent_fail_count(window_minutes=window, action_key=action_key)
    except Exception as exc:
        logger.warning("熔断计数查询异常: %s", exc.__class__.__name__)
        return -1, f"熔断计数查询异常({exc.__class__.__name__}), 按 -1 送 rego ⇒ 判已熔断"
    if not isinstance(res, dict):
        return -1, f"熔断计数返回非对象({type(res).__name__}), 按 -1 送 rego ⇒ 判已熔断"
    count = res.get("count")
    if not res.get("ok") or isinstance(count, bool) or not isinstance(count, int):
        err = str(res.get("error") or "count 不可解析")[:120]
        return -1, f"熔断计数不可信({err}), 按 -1 送 rego ⇒ 判已熔断"
    return max(-1, count), ""


def _ledger(event: str, verdict: str, scope: str, detail: str) -> None:
    """写台账(红线②的落点)。

    `store.ledger` 自身不抛, 这里再包一层是防"台账层将来改坏"把决策路径一起
    带崩 —— 决策结果比台账更重要, 但写不进去必须 warning, 绝不静默。
    detail 先合并空白再截断: 台账是单行文本列, 换行会让观测面的表格错位。
    """
    text = " ".join((detail or "").split())[:MAX_REASON]
    try:
        store.ledger(event, verdict, scope, "", text)
    except Exception as exc:
        logger.warning("台账写入失败(%s/%s): %s", event, verdict, exc.__class__.__name__)


def _elapsed_ms(started: float) -> int:
    """耗时(毫秒)。用 monotonic: 系统时钟被 NTP 拨动时不该出现负耗时。"""
    return max(0, int((time.monotonic() - started) * 1000))


def _blank(action_key: str, mode: str, hh: int, tz: float) -> dict:
    """15 键骨架(红线③)。evaluate 的**每一条** return 路径都从它出发,
    于是"缺键"在结构上不可能发生, 而不必靠每个分支各自记着补齐。

    初值即最保守态: ok=False / locked=True / route=L0 / engine=locked,
    只有走完全部闸门才会被翻成放行态。
    """
    checks = dict(_DEFAULT_CHECKS)
    checks["hour_local"] = hh
    return {
        "action_key": action_key,
        "ceiling_effective": L0,
        "ceiling_requested": L2,
        "checks": checks,
        "degraded": [],
        "elapsed_ms": 0,
        "engine": ENGINE_LOCKED,
        "hour_local": hh,
        "locked": True,
        "meta": dict(META_UNKNOWN),
        "mode": mode,
        "ok": False,
        "route": L0,
        "route_reason": REASON_L0_SUGGEST,
        "tz_offset_hours": tz,
    }


def _lock(res: dict, reason: str, *, engine: str, event: str,
          verdict: str, detail: str = "") -> dict:
    """钳到 L0 并留痕。**不新增 RESULT_KEYS 之外的键** —— 键集是对外契约,
    多一个键就意味着观测面与测试要各自多认一个字段(蓝本 out 结构随分支变键
    的教训: 上游 `.get()` 拿到 None 就当"没有意见"继续跑)。"""
    res["ok"] = False
    res["locked"] = True
    res["engine"] = engine
    res["route"] = L0
    res["ceiling_effective"] = L0
    res["route_reason"] = (reason or REASON_L0_SUGGEST)[:MAX_REASON]
    text = " | ".join(x for x in (detail, reason, *res["degraded"]) if x)[:MAX_REASON]
    _ledger(event, verdict, res["action_key"], text)
    return res


def _settle(res: dict, started: float) -> dict:
    res["elapsed_ms"] = _elapsed_ms(started)
    return res


# ============================================================== 决策入口
def evaluate(action_key: str, *, confidence: object = None, ceiling: str = L2,
             recent_fail_count: object = None, is_maintain_override: bool = False,
             hour: object = None, now: datetime | None = None) -> dict:
    """一次档位决策。返回固定 15 键(见 RESULT_KEYS), route 恒为 L0/L1/L2。

    闸门顺序即审计顺序, **不可调换**:
        mode=off → ceiling 非法/为 L0 → 配置不可信/紧急锁 → 熔断计数
        → 问 OPA → 校验 OPA 回显 → 采纳
    越靠前越"不依赖外部服务"。把不依赖 OPA 的闸门排前面, 于是 OPA 挂掉时
    仍能给出**有成因**的 L0("配置不可信"/"紧急锁"), 而不是一句无差别的
    "连不上"—— 排障时这两者的处置动作完全不同。

    刻意**不提供** `fail_window_minutes` 覆盖参数: 窗口是 FAIL_WINDOW_MINUTES
    单点定义的常量, 开放覆盖就等于开出"传 window=1 分钟绕过熔断"的作弊面,
    并与该常量的注释自相矛盾。调用方若确需自定义计数, 已有 `recent_fail_count`
    这个显式逃生口(它会被完整回显进 checks, 审计上看得见是外部塞进来的)。
    """
    started = time.monotonic()
    mode, mode_notes = configured_mode()
    tz = tz_offset_hours()
    key = _norm_action_key(action_key)
    notes: list[str] = list(mode_notes)
    hh = _norm_hour(hour, now, notes)
    res = _blank(key, mode, hh, tz)
    res["degraded"].extend(notes)

    if mode == MODE_OFF:
        return _settle(_lock(res, REASON_MODE_OFF, engine=ENGINE_LOCKED,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=LOCK_MODE_OFF), started)

    requested, req_ok = _norm_ceiling(ceiling)
    if not req_ok:
        res["ceiling_requested"] = L0
        return _settle(_lock(res, REASON_CEILING_UNKNOWN, engine=ENGINE_LOCKED,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=f"{LOCK_CEILING}:ceiling={str(ceiling)[:60]!r}"), started)
    res["ceiling_requested"] = requested
    if requested == L0:
        # 显式只要 L0 ⇒ 压根不必问 OPA。这是"人主动选最保守档", 不是故障:
        # ok=True / locked=False / engine=none, 也不写 incorrect 台账。
        res["ok"] = True
        res["locked"] = False
        res["engine"] = ENGINE_NONE
        res["route_reason"] = REASON_L0_SUGGEST
        return _settle(res, started)

    config, cfg_degraded, cfg_locked, lock_reason = build_config()
    res["degraded"].extend(cfg_degraded)
    if cfg_locked:
        if lock_reason == LOCK_EMERGENCY:
            # 人拉的安全闸 ⇒ verdict=correct(系统行为符合预期), 事件用 policy_deny。
            res["checks"]["emergency_lock_on"] = True
            return _settle(_lock(res, REASON_EMERGENCY_LOCK, engine=ENGINE_LOCKED,
                                 event=EVENT_POLICY_DENY, verdict="correct",
                                 detail=LOCK_EMERGENCY), started)
        res["checks"]["cfg_complete"] = False
        return _settle(_lock(res, REASON_CFG_UNTRUSTED, engine=ENGINE_LOCKED,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=LOCK_CFG_UNTRUSTED), started)
    res["checks"]["cfg_complete"] = True

    conf, conf_note = _norm_confidence(confidence)
    if conf_note:
        res["degraded"].append(conf_note)
    fails, fail_note = _recent_fails(recent_fail_count, FAIL_WINDOW_MINUTES, key)
    if fail_note:
        res["degraded"].append(fail_note)
    override = bool(is_maintain_override)
    res["checks"]["confidence"] = conf
    res["checks"]["recent_fail_count"] = fails
    res["checks"]["maintain_override"] = override

    # 红线①: 送进 OPA 的只有这六个标量。慢 SQL 原文、DSN、指标标签、通知正文
    # 一律不进决策输入(它们会经 opa eval 的 stdin 落到子进程, 也会经 HTTP 落到
    # OPA server 的日志里)。
    input_doc = {"action_key": key, "confidence": conf, "hour_local": hh,
                 "recent_fail_count": fails, "is_maintain_override": override,
                 "tz_offset_hours": tz}
    query = f"{CEILING_PACKAGE[requested]}.out"
    value, engine, qnotes = _query(query, input_doc, config, mode)
    res["engine"] = engine
    res["degraded"].extend(n for n in qnotes if n)
    if value is None:
        return _settle(_lock(res, REASON_OPA_UNREACHABLE, engine=ENGINE_NONE,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=LOCK_OPA_DOWN), started)

    if not isinstance(value, dict):
        return _settle(_lock(res, REASON_OPA_BAD_RESULT, engine=ENGINE_NONE,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=f"{LOCK_BAD_RESULT}:result={type(value).__name__}"), started)
    raw_route = value.get("route")
    route = raw_route.strip().upper() if isinstance(raw_route, str) else ""
    if route not in ROUTES:
        return _settle(_lock(res, REASON_ROUTE_UNKNOWN, engine=ENGINE_NONE,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=f"{LOCK_BAD_RESULT}:route={str(raw_route)[:20]!r}"), started)
    echoed_ceiling, echo_ok = _norm_ceiling(value.get("ceiling"))
    if not echo_ok or echoed_ceiling != requested:
        # 查的是 l2 包却回显 ceiling=L1 ⇒ 策略包被换过。不猜、不放行。
        return _settle(_lock(res, REASON_CEILING_MISMATCH, engine=ENGINE_NONE,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=f"{LOCK_BAD_RESULT}:ceiling="
                                    f"{str(value.get('ceiling'))[:20]!r}≠{requested}"), started)
    if RANK[route] > RANK[requested]:
        return _settle(_lock(res, REASON_CEILING_VIOLATED, engine=ENGINE_NONE,
                             event=EVENT_OPA, verdict="incorrect",
                             detail=f"{LOCK_CEILING}:route={route}>{requested}"), started)

    merged = dict(_DEFAULT_CHECKS)
    raw_checks = value.get("checks")
    if isinstance(raw_checks, dict):
        merged.update(raw_checks)
    else:
        res["degraded"].append(
            f"OPA 未返回 checks 对象({type(raw_checks).__name__}), 用保守默认值")
    raw_meta = value.get("meta")
    if isinstance(raw_meta, dict) and raw_meta:
        res["meta"] = dict(raw_meta)
    else:
        res["meta"] = dict(META_UNKNOWN)
        res["degraded"].append("OPA 未返回 meta 对象, 按最保守的未登记动作处理")
    # 这四个值以**本模块算出的**为准, 不回信 rego 的回显: 小时数是维护窗口的
    # 唯一口径, 置信分/失败次数/override 是刚送进去的输入。rego 回显与注入不同步
    # 只可能是策略包被改过, 那时该走上面几道上锁闸而不是在这里静默采信。
    merged["hour_local"] = hh
    merged["confidence"] = conf
    merged["recent_fail_count"] = fails
    merged["maintain_override"] = override
    res["checks"] = merged

    echoed_tz = value.get("tz_offset_hours")
    if (isinstance(echoed_tz, (int, float)) and not isinstance(echoed_tz, bool)
            and abs(float(echoed_tz) - tz) > 1e-9):
        res["degraded"].append(f"OPA 回显 tz_offset_hours={echoed_tz}≠注入 {tz}")
    echoed_key = value.get("action_key")
    if echoed_key != key:
        res["degraded"].append(f"OPA 回显 action_key={str(echoed_key)[:32]!r}≠{key!r}")

    reason = value.get("route_reason")
    res["ok"] = True
    res["locked"] = False
    res["route"] = route
    res["ceiling_effective"] = requested
    res["route_reason"] = (reason.strip() if isinstance(reason, str) and reason.strip()
                           else REASON_L0_SUGGEST)[:MAX_REASON]

    # 成功侧至多写一条台账: L2 是真放行必须留痕; 有降级项写 unknown(结论可用但
    # 依据不完整, 不能谎报 correct); 黑名单/未登记被拦下写 policy_deny+correct。
    # 其余(L1 且依据完整)不写 —— 每次巡检都刷一条会让台账失去信噪比。
    if route == L2:
        _ledger(EVENT_POLICY, "correct", key,
                f"route=L2 ceiling={requested} | {res['route_reason']}")
    elif res["degraded"]:
        joined = " ; ".join(res["degraded"])[:300]
        _ledger(EVENT_POLICY, "unknown", key,
                f"route={route} 降级 {len(res['degraded'])} 项: {joined}")
    elif merged.get("is_black_action") or not merged.get("is_known_action"):
        _ledger(EVENT_POLICY_DENY, "correct", key, f"route={route} | {res['route_reason']}")
    return _settle(res, started)


# ============================================================== 动作目录
def _catalog(*, quiet: bool = False) -> dict:
    """读 `data.ops.autonomy.shared.catalog` —— 风险等级/黑名单的唯一真值出口。

    **刻意不做缓存**: 黑名单变更必须立即生效, 陈旧缓存本身就是正确性风险
    (蓝本 BUG#2 在钉钉回调侧硬编码第二份名单, 等价于一份永不失效的缓存)。
    catalog 只在 status() 与规划期被查, 不在每次决策的热路径上, 因此不缓存
    的代价可以接受。quiet=True 供 status() 用: 观测面每次刷新都写一条
    incorrect 台账会把真故障淹掉。
    """
    started = time.monotonic()
    mode, notes = configured_mode()
    degraded = list(notes)
    actions: dict = {}
    engine = ENGINE_NONE
    if mode == MODE_OFF:
        degraded.append(REASON_MODE_OFF)
    else:
        value, engine, qnotes = _query(QUERY_CATALOG, {}, None, mode)
        degraded.extend(n for n in qnotes if n)
        if isinstance(value, dict):
            actions = {k: v for k, v in value.items()
                       if isinstance(k, str) and isinstance(v, dict)}
            dropped = len(value) - len(actions)
            if dropped:
                degraded.append(f"catalog 含 {dropped} 个非法条目, 已丢弃")
        elif value is not None:
            degraded.append(f"catalog 非对象({type(value).__name__})")
    if len(actions) > MAX_CATALOG_ACTIONS:
        degraded.append(f"catalog 条目数 {len(actions)} 超上限 {MAX_CATALOG_ACTIONS}, 截断")
        actions = dict(sorted(actions.items())[:MAX_CATALOG_ACTIONS])
    ok = bool(actions)
    if not ok and not quiet:
        _ledger(EVENT_OPA, "incorrect", "catalog",
                " | ".join(x for x in (LOCK_OPA_DOWN, *degraded) if x)[:MAX_REASON])
    return {"ok": ok, "actions": actions, "count": len(actions), "engine": engine,
            "degraded": degraded, "elapsed_ms": _elapsed_ms(started),
            "checked_at": store.utcnow()}


def catalog() -> dict:
    """对外出口: 动作目录(带 degraded 与引擎信息, 失败会留痕)。"""
    return _catalog(quiet=False)


def _actions_of(cat: dict | None) -> dict:
    """取 action_key → meta 映射。调用方已有 catalog 结果就复用, 否则现查一次。"""
    if isinstance(cat, dict):
        actions = cat.get("actions")
        if isinstance(actions, dict):
            return actions
    return _catalog(quiet=True)["actions"]


def risk_of(action_key: str, cat: dict | None = None) -> tuple[str, bool]:
    """动作风险等级。返回 (risk, ok)。

    查不到 / 目录不可用 / risk 不在 RISKS 内 ⇒ ("black", False)。fail-closed
    把未登记动作当最高风险, 于是 `is_blacklisted` 对一切没在 rego 里登记过的
    动作都返回 True —— 这就是"Agent 不能自己给自己提权"在 Python 侧的落点:
    想解除拦截只能改 autonomy_shared.rego 并走人工评审。
    """
    meta = _actions_of(cat).get(_norm_action_key(action_key))
    if not isinstance(meta, dict):
        return "black", False
    risk = meta.get("risk")
    if not isinstance(risk, str) or risk not in RISKS:
        return "black", False
    return risk, True


def is_blacklisted(action_key: str, cat: dict | None = None) -> bool:
    """是否黑名单动作(未登记 ⇒ 视作黑名单, 见 risk_of)。"""
    return risk_of(action_key, cat)[0] == "black"


def max_autonomy(action_key: str, cat: dict | None = None) -> str:
    """该动作允许到达的最高档位; 目录不可用或取值非法一律 L0。"""
    meta = _actions_of(cat).get(_norm_action_key(action_key))
    if not isinstance(meta, dict):
        return L0
    value = meta.get("max_autonomy")
    text = value.strip().upper() if isinstance(value, str) else ""
    return text if text in ROUTES else L0


def known_actions(cat: dict | None = None) -> list[str]:
    """已登记的动作键(排序返回, 保证跨进程/跨次调用顺序稳定)。"""
    return sorted(_actions_of(cat))


def blacklist(cat: dict | None = None) -> list[str]:
    """黑名单动作键。**由 catalog 派生**(与 rego 的 blacklist 同源于 action_meta)
    ⇒ 构造上不可能漂移。这正是蓝本 BUG#2 的修法: 那边在钉钉回调侧另抄了一份
    DANGEROUS_ACTIONS, 改一处忘一处。"""
    return sorted(k for k, v in _actions_of(cat).items()
                  if isinstance(v, dict) and v.get("risk") == "black")


def _rego_blacklist(mode: str) -> tuple[list[str] | None, list[str]]:
    """直接问 rego 要 `blacklist` 集合, 用于与 Python 派生值交叉校验。

    校验的意义: 若有人把 action_meta 里某个动作的 risk 从 black 下调, 两个值
    会同时变化因而**校验不出来**; 但若只改了 catalog 出口或只改了 blacklist
    规则(两处不同源的手改), 就会不一致 ⇒ status().ok=False。它抓的是"半改",
    不是"全改"—— 全改只能靠 rego 文件的人工评审, 这一点在 status 里不谎报。
    """
    notes: list[str] = []
    if mode == MODE_OFF:
        return None, [REASON_MODE_OFF]
    value, _, qnotes = _query(QUERY_BLACKLIST, {}, None, mode)
    notes.extend(n for n in qnotes if n)
    if isinstance(value, list):
        return sorted(str(x) for x in value), notes
    if value is not None:
        notes.append(f"blacklist 非数组({type(value).__name__})")
    return None, notes


# ============================================================== 观测面
def status() -> dict:
    """只读自检。

    硬规则⑩的落点: **不回显任何绝对路径**(OPA 二进制只给文件名, 策略目录只给
    目录名), 不回显 DSN/凭据, OPA 地址经 mask_url 只剩 scheme+host+port。
    内部细节进 logger, 不进观测面。

    ok=True 的含义是"自治面当前可用": 有引擎、有策略、黑名单自洽、且没被上锁。
    紧急锁开着时 ok=False —— 那不是故障, 但确实"不能自动执行", 观测面按同一个
    语义收口, 由 locked/lock_reason 区分成因。
    """
    started = time.monotonic()
    mode, mode_notes = configured_mode()
    degraded = list(mode_notes)

    pdir = policy_dir()
    dir_ok = pdir.is_dir()
    rego_files: list[str] = []
    if dir_ok:
        with contextlib.suppress(OSError):
            rego_files = sorted(p.name for p in pdir.glob("*.rego"))
    else:
        degraded.append(f"策略目录不存在: {pdir.name}")
    if not rego_files:
        degraded.append("策略目录内没有可用的 .rego 文件")

    url = opa_url()
    bin_found = opa_binary() is not None
    if mode == MODE_HTTP and not url:
        degraded.append("mode=http 但未配置合法的 PGOPS_OPA_URL")
    if mode == MODE_EVAL and not bin_found:
        degraded.append("mode=eval 但 OPA 二进制未找到")
    engine_ready = mode != MODE_OFF and bool(rego_files) and (
        (mode == MODE_HTTP and bool(url))
        or (mode == MODE_EVAL and bin_found)
        or (mode == MODE_AUTO and (bool(url) or bin_found)))
    if mode != MODE_OFF and not engine_ready:
        degraded.append("无可用 OPA 引擎(HTTP 地址与二进制均不可用)")

    config, cfg_degraded, cfg_locked, lock_reason = build_config()
    degraded.extend(cfg_degraded)

    cat = _catalog(quiet=True)
    degraded.extend(cat["degraded"])
    py_black = blacklist(cat)
    rego_black, black_notes = _rego_blacklist(mode)
    degraded.extend(black_notes)
    consistent = bool(cat["ok"]) and rego_black is not None and rego_black == py_black
    if not consistent:
        degraded.append("黑名单交叉校验未通过(rego 集合与 catalog 派生值不一致或不可用)")

    return {
        "ok": bool(engine_ready and dir_ok and rego_files and consistent and not cfg_locked),
        "mode": mode,
        "engine_available": bool(engine_ready),
        "opa_binary_found": bin_found,
        "opa_binary_name": Path(opa_command_name()).name,
        "opa_url_masked": mask_url(url),
        "policy_dir": pdir.name,
        "rego_files": rego_files,
        "tz_offset_hours": tz_offset_hours(),
        "hour_local": hour_local(),
        "config": {k: config.get(k) for k in CONFIG_KNOBS},
        "config_degraded": cfg_degraded,
        "locked": bool(cfg_locked),
        "lock_reason": lock_reason or LOCK_NONE,
        "catalog_ok": bool(cat["ok"]),
        "catalog_count": cat["count"],
        "blacklist": py_black,
        "blacklist_consistent": consistent,
        "timeout_seconds": timeout_seconds(),
        "degraded": degraded,
        "checked_at": store.utcnow(),
        "elapsed_ms": _elapsed_ms(started),
    }
