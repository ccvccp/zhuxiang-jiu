"""PG 运维自治回路 · 端到端贯通验证脚本(三门禁的第三道)

为什么需要它(单元测试覆盖不到的部分)
------------------------------------------------------------------
    九个 `test_pgops_*_p0.py` 各自把一个服务钉死, 但**服务之间的字段传导**没有任何
    一处被验证过: analyst 算出的 action_key 是否原样进了 planner 的 runbook、runbook
    的 22 个键是否恰好是 executor 闸①要的形状、executor 写的台账事件名是否恰好是
    `recent_fail_count` 数的那一类。这类断裂在单测里全绿、在真链路上静默失效 ——
    正是红线②最忌讳的形态。本脚本进程内跑真链路(不走 HTTP), 只断言跨层不变量。

三阶段
------------------------------------------------------------------
    A 全链贯通  灌 10 个连续越阈的磁盘样本 → analyst → planner → executor(干跑) →
                review, 逐层验键集恒定与 `ok == (verdict != incorrect)`。
    B 闸⑤与脚本契约  executor.script_path 的六个拒绝理由逐一对上, 再用 subprocess
                真跑一次 pgops_disk_clean.py, 验 PAYLOAD_KEYS 与退出码 0。
    C fail-closed  OPA 显式停用 ⇒ 恒定上锁 L0 + review 判 unknown; 转发关闭 ⇒
                notify_log 落 degraded(裁定④: 台账即真值); 形状闸拦下的动作写
                `execute_skip` 而非 `execute`, 故**不污染熔断计数**。

刻意不做的事
------------------------------------------------------------------
    · 不断言"OPA 一定给出了 disk_clean_logs 的 L2 天花板": 那取决于本机有没有 opa
      二进制。脚本先探测 `catalog()`: 可用时验 planner 真产出 runbook, 不可用时验
      fail-closed 压回 L0 —— 两条都是真断言, 都不依赖机器状态。但 A6/A7(键集恒定 +
      action_key 跨层传导)**不跟着这个分支走**: catalog 不可用时兜底用
      `planner.build_runbook` 造一份 runbook, 于是跨层不变量照样被验到。
    · 不断言 `sensor.run_collect` 的 verdict: 真机磁盘/psutil 采不到会走 hard gap
      判 incorrect, 那是**正确行为**。改为断言跨层不变量 `ok == (verdict != incorrect)`。
    · 不碰真库: `PGOPS_HOME` 指向独立临时目录, 跑完即弃。但 OPA 二进制**指回仓内**
      (`PGOPS_OPA_BIN`): 它的第二优先档在 `store.home()` 之下, 跟着 PGOPS_HOME 一起
      被隔离就会连带关掉策略引擎(详见 `isolate()` 的说明)。

门禁口径: 全过 ⇒ 打印 `RESULT=PASS` 并退出 0; 任一断言失败 ⇒ `RESULT=FAIL` + 退出 1。
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import pgops_analyst_service as analyst
from services import pgops_executor_service as executor
from services import pgops_notify_service as notify
from services import pgops_planner_service as planner
from services import pgops_policy_service as policy
from services import pgops_review_service as review
from services import pgops_sensor_service as sensor
from services import pgops_store_service as store

#: 越阈样本数。必须 >= analyst.min_streak()(默认 2)才能过误报抑制闸 a, 且每个样本的
#: collect_time 互异 —— `_series_buckets` 的桶键就是 collect_time 原字符串, 同刻多行
#: 会被聚合成一个桶(那是给"多块盘各一行"用的), 于是 10 行同刻只有 streak=1。
SAMPLES = 10
#: 相邻样本间隔(秒)。10 个样本共跨 9 分钟, 恰好落在 analyst.window_minutes()(默认
#: 10 分钟)之内 —— 超出窗口 latest_value 会读成 no_data, 全链在第一步就断。
STEP_SECONDS = 60
#: 灌入值: 同时越过 RULES 里 disk>=90(→disk_clean_logs, ceiling L2, base 85.0)与
#: disk>=80(→disk_usage_review, ceiling L0, base 60.0)两条规则。`_rule_strength`
#: 按 (base_confidence, ceiling 序) 择优 ⇒ top-1 恒为 disk_clean_logs。
DISK_VALUE = 92.0

SCRIPT_NAME = "pgops_disk_clean.py"
SCRIPT_SUBPROC_TIMEOUT = 120.0

CHECKS: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    """断言并记账。detail 只放**非敏感**的诊断串(键名/计数), 不放 SQL 与绝对路径。"""
    if not cond:
        raise AssertionError(f"{label} :: {detail}" if detail else label)
    CHECKS.append(label)


def keys_eq(got: object, want: tuple[str, ...], label: str) -> None:
    """键集恒定(红线③)。用集合相等而非 len: 少键与多键都是契约破坏。"""
    check(isinstance(got, dict), f"{label}: 返回不是 dict", str(type(got).__name__))
    missing = [k for k in want if k not in got]  # type: ignore[operator]
    extra = [k for k in got if k not in want]  # type: ignore[operator]
    check(not missing and not extra, f"{label}: 键集漂移",
          f"missing={missing[:6]} extra={extra[:6]}")


def invariant(res: dict, label: str) -> None:
    """全链统一的 `ok = (verdict != incorrect)`。

    断言这条而不是断言具体 verdict: 后者依赖本机有没有 OPA/psutil/PG, 前者是六个
    服务共同的语义契约 —— unknown(数据不完整, 不敢下结论)必须 ok=True, 否则观测面
    会把"查不到"渲染成"出故障了"。
    """
    check(res["ok"] == (res["verdict"] != "incorrect"),
          f"{label}: ok 与 verdict 不一致",
          f"ok={res['ok']} verdict={res['verdict']}")


def isolate() -> Path:
    """独立临时库 + 全程不外发通知 + 策略引擎仍指向仓内真二进制。

    转发默认是**开**的(notify.forward_enabled), demo 若不关就会真去投管理员消息。
    notify 侧的词表是 `forward_enabled()` 里的字面量元组(无模块级常量可引), 故这里
    写字面量 "off" 后**立刻反向断言 forward_enabled() 的结果**: 词表若哪天变更, demo
    会 FAIL 而不是静默地把转发开着跑完(那是"关掉了但没关掉", 红线②最忌讳的形态)。

    `opa_binary()` 的第二优先档是 `store.home()/.tools/opa/opa.exe`, 而下面要把
    PGOPS_HOME 指到临时目录做库隔离 —— **顺序错了就会连带把策略引擎隔离掉**:
    catalog 恒不可用 ⇒ planner 把每个动作都判 blacklisted ⇒ runbook 一条不产。
    故先在改 env 之前解析出真二进制, 再用 PGOPS_OPA_BIN(最高优先档)显式指回去:
    库隔离, 策略不隔离。路径不硬编码, OPA_RELPATH 的单一真值仍只在 policy 侧。
    只在解析结果是**绝对路径且真存在**时才写 env: 第三优先档(PATH 上的 `opa`)按
    设计只回名字不回路径, 把裸名字塞进 PGOPS_OPA_BIN 会让它按 cwd 判 is_file
    而落空, 反而弄坏本来可用的 PATH 二进制(不写 env 则行为与未隔离时一致)。
    """
    opa_bin = policy.opa_binary()          # 必须在改 PGOPS_HOME 之前求值
    tmp = Path(tempfile.mkdtemp(prefix="pgops-demo-"))
    (tmp / ".trae").mkdir(parents=True, exist_ok=True)
    os.environ[store._ENV_HOME] = str(tmp)
    os.environ[notify._ENV_FORWARD] = "off"
    os.environ[policy._ENV_OPA_MODE] = policy.MODE_AUTO
    if opa_bin is not None and opa_bin.is_absolute() and opa_bin.is_file():
        os.environ[policy._ENV_OPA_BIN] = str(opa_bin)
    check(notify.forward_enabled() == (False, "forward_off"),
          "隔离失败: 转发未真正关闭", str(notify.forward_enabled()))
    return tmp


def stage_a(tmp: Path) -> None:
    """阶段A: 真链路贯通(sensor → analyst → planner → executor → review)。"""
    db = store.init_db()
    check(bool(db) and Path(db).exists(), "A1 init_db 未落库", str(db)[:80])

    now = datetime.now(UTC)
    rows = [{"metric_name": sensor.M_DISK_USED_PCT,
             "metric_value": DISK_VALUE,
             "collect_time": (now - timedelta(seconds=STEP_SECONDS * i))
                             .isoformat(timespec="seconds"),
             "tags": {"demo": "stage_a"},
             "source": "pgops_demo"} for i in range(SAMPLES)]
    rec = store.record_metrics(rows)
    keys_eq(rec, ("ok", "rows", "ids", "skipped", "error"), "A2 record_metrics 键集")
    check(rec["ok"] and rec["rows"] == SAMPLES and rec["skipped"] == 0,
          "A2 灌数据未全部落库", f"rows={rec['rows']} skipped={rec['skipped']}")

    # persist=False: 真机采集会把 host_disk_used_pct 的**真实值**写进同一个库, 与灌入
    # 的 92.0 争 latest_value 的"最近一个桶" ⇒ streak 变成 1 ⇒ 闸 a 不过。只采不落。
    sc = sensor.run_collect(persist=False)
    keys_eq(sc, sensor.RESULT_KEYS, "A3 sensor 键集")
    invariant(sc, "A3 sensor")

    ana = analyst.run_analyze(persist=True)
    keys_eq(ana, analyst.RESULT_KEYS, "A4 analyst 键集")
    invariant(ana, "A4 analyst")
    check(ana["action_key"] == "disk_clean_logs", "A4 闸a未过或择优错误",
          f"action_key={ana['action_key']} findings={len(ana['findings'])} "
          f"suppressed={len(ana['suppressed'])}")
    check(ana["ceiling"] in policy.ROUTES, "A4 ceiling 非法", str(ana["ceiling"]))

    cat = policy.catalog()
    opa_live = bool(cat.get("ok"))
    pl = planner.run_plan(analysis=ana, persist=True, notify_on=False)
    keys_eq(pl, planner.RESULT_KEYS, "A5 planner 键集")
    invariant(pl, "A5 planner")
    check(pl["route"] in policy.ROUTES, "A5 route 非法", str(pl["route"]))
    if opa_live:
        # OPA 可用 ⇒ 黑名单真值来自 catalog, disk_clean_logs 不在其中 ⇒ 必须出 runbook。
        check(bool(pl["runbooks"]), "A5 OPA 可用却未产出 runbook",
              f"skipped={[s.get('reason') for s in pl['skipped']][:4]}")
    else:
        # OPA 不可用 ⇒ 配置判不可信 ⇒ 恒定上锁 L0(fail-closed 的定义性后果)。
        check(pl["route"] == policy.L0, "A5 OPA 不可用却未压回 L0", str(pl["route"]))

    # A6/A7 **无条件执行**: runbook 优先取 planner 真产出的那条, catalog 不可用时用
    # planner 的公开面 build_runbook 兜底(其契约是"永不抛、永不缺键")。刻意不把这两组
    # 断言挂在 `if pl["runbooks"]` 之下 —— 那样一旦本机缺 opa 二进制, 它们一次都不
    # 执行而 demo 照样打印 PASS: 名义通过、核心覆盖静默消失, 正是红线②最忌的形态。
    check(bool(ana["root_causes"]), "A5 有 action_key 却无根因", str(ana["action_key"]))
    rbs = pl["runbooks"] or [planner.build_runbook(ana["root_causes"][0], cat=cat)]
    rb = rbs[0]
    keys_eq(rb, planner.RUNBOOK_KEYS, "A6 runbook 键集")
    # 跨层传导: analyst 的 action_key 必须原样到 runbook, 中间不许被改写或丢空。
    check(rb["action_key"] == ana["action_key"], "A6 action_key 跨层断裂",
          f"analyst={ana['action_key']} runbook={rb['action_key']}")
    check(pl["action_key"] == ana["action_key"], "A6 action_key 未回显到 plan 顶层",
          str(pl["action_key"]))
    check(rb["dispatch"] in planner.DISPATCHES, "A6 dispatch 非法", str(rb["dispatch"]))

    ex = executor.execute_runbook(rb, approved=True, persist=True,
                                  notify_on=False, dry_run=True)
    keys_eq(ex, executor.RESULT_KEYS, "A7 executor 键集")
    invariant(ex, "A7 executor")
    # dry_run 在 execute_runbook 的返回体初始化时就填好, 五道闸任何一道提前 return
    # 都保留它 ⇒ 这条断言与"走到哪一闸"无关, 只钉住"干跑标记不会被中途丢掉"。
    check(ex["dry_run"] is True, "A7 干跑标记未生效", str(ex["dry_run"]))
    check(ex["action_key"] == ana["action_key"], "A7 action_key 未传导到 executor",
          str(ex["action_key"]))
    # 干跑被授权 ⇒ 必须落到终态之一; 被闸门拦下 ⇒ skipped 且带 reason。二者必居其一,
    # "既没执行也没理由"才是真故障(红线②)。
    check(ex["execute_result"] in executor.EXEC_TERMINAL + (executor.R_SKIPPED,),
          "A7 execute_result 越界", str(ex["execute_result"]))
    check(bool(ex["execute_result"]) and (
        ex["execute_result"] != executor.R_SKIPPED or bool(ex["reason"])),
        "A7 拦下却无理由", f"result={ex['execute_result']} reason={ex['reason']}")

    rev = review.run_review(persist=True)
    keys_eq(rev, review.REVIEW_KEYS + review.RUN_EXTRA_KEYS, "A8 review 键集")
    invariant(rev, "A8 review")
    check(rev["notify_enabled"] is True, "A8 评审通知默认应为开启", str(rev["notify_enabled"]))
    check(rev["catalog_ok"] is opa_live, "A8 catalog_ok 与探测结果不一致",
          f"catalog_ok={rev['catalog_ok']} opa_live={opa_live}")

    lg = store.list_ledger(limit=200)
    check(lg["ok"] and lg["count"] > 0, "A9 台账为空(红线②: 不允许静默)",
          f"count={lg.get('count')} error={lg.get('error')}")
    print(f"  [A] opa_live={opa_live} engine={cat.get('engine')} route={pl['route']} "
          f"verdict(sensor/analyst/plan/review)={sc['verdict']}/{ana['verdict']}/"
          f"{pl['verdict']}/{rev['verdict']} ledger={lg['count']} db={Path(db).name}")


def stage_b(tmp: Path) -> None:
    """阶段B: 闸⑤脚本白名单 + 脚本自身的输出契约。"""
    cases = (
        ("", executor.SCRIPT_EMPTY),
        ("../../etc/passwd", executor.SCRIPT_NOT_BASENAME),
        ("sub/dir/ok.py", executor.SCRIPT_NOT_BASENAME),
        ("notes.txt", executor.SCRIPT_NOT_PYTHON),
        ("nope_not_here.py", executor.SCRIPT_MISSING),
    )
    for name, want in cases:
        path, err = executor.script_path(name)
        check(err == want, f"B1 script_path({name!r}) 拒绝理由不符", f"got={err!r} want={want!r}")
        check(path == Path(), f"B1 script_path({name!r}) 被拒却回了路径", str(path)[:80])

    path, err = executor.script_path(SCRIPT_NAME)
    check(err == "" and path.is_file(), "B2 白名单脚本解析失败", f"err={err!r}")
    check(path.parent == executor.scripts_root(), "B2 脚本父目录不是白名单根(路径穿越)",
          str(path.parent.name))

    # 有 __main__ 保护 ⇒ 加载只为取契约常量, 不会触发执行。
    spec = importlib.util.spec_from_file_location("pgops_disk_clean_demo", path)
    check(spec is not None and spec.loader is not None, "B3 spec 加载失败", SCRIPT_NAME)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    check(mod.ACTION_KEY == "disk_clean_logs", "B3 脚本 ACTION_KEY 与 PLAYBOOK 不一致",
          str(mod.ACTION_KEY))
    check(len(mod.PAYLOAD_KEYS) == 19, "B3 PAYLOAD_KEYS 数量漂移", str(len(mod.PAYLOAD_KEYS)))
    check(mod.EXIT_OK == 0, "B3 EXIT_OK 不是 0(非 0 会被记 failed 并进熔断)", str(mod.EXIT_OK))

    # 真跑一次干跑: 空 root ⇒ 4 个白名单目录全 dir_absent ⇒ matched=0 ⇒ 不触发
    # EXIT_NOEFFECT(它要求 matched>0 且 deleted==0), 故恒退 EXIT_OK。
    root = tmp / "clean-root"
    root.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, mod.ENV_ROOT: str(root), mod.ENV_RETENTION: "14"}
    proc = subprocess.run(
        [sys.executable, str(path), "--action", mod.ACTION_KEY,
         "--runbook-id", "demo-stage-b", "--dry-run"],
        capture_output=True, text=True, timeout=SCRIPT_SUBPROC_TIMEOUT,
        cwd=str(tmp), env=env, check=False)
    check(proc.returncode == mod.EXIT_OK, "B4 脚本干跑退出码非 0",
          f"rc={proc.returncode} stderr={proc.stderr.strip()[:120]}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    check(bool(lines), "B4 脚本未输出契约行", proc.stdout[:120])
    payload = json.loads(lines[-1])
    check(set(payload) == set(mod.PAYLOAD_KEYS), "B4 契约行键集漂移(红线③)",
          f"missing={[k for k in mod.PAYLOAD_KEYS if k not in payload][:6]}")
    check(payload["dry_run"] is True and payload["matched"] == 0,
          "B4 干跑口径不符", f"dry_run={payload['dry_run']} matched={payload['matched']}")
    print(f"  [B] reject_cases={len(cases)} payload_keys={len(payload)} "
          f"rc={proc.returncode} dirs_scanned={payload['dirs_scanned']}")


def stage_c(tmp: Path) -> None:
    """阶段C: fail-closed + 台账即真值 + 熔断计数的口径分离。"""
    # 熔断窗口只有 policy.FAIL_WINDOW_MINUTES 一处真值 ⇒ 用它调用, 再验回显一致。
    before = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)
    keys_eq(before, ("ok", "count", "since", "window_minutes", "action_key", "error"),
            "C1 recent_fail_count 键集")
    check(before["ok"] and before["window_minutes"] == policy.FAIL_WINDOW_MINUTES,
          "C1 熔断窗口未从 policy 单一真值传导", str(before["window_minutes"]))

    # 形状闸: 空 runbook 缺 22 个键 ⇒ 闸①拦下, 写 `execute_skip` 而**不是** `execute`。
    ex0 = executor.execute_runbook({}, persist=True, notify_on=False)
    keys_eq(ex0, executor.RESULT_KEYS, "C2 executor 键集(被拒路径)")
    check(ex0["reason"] == executor.DENY_SHAPE, "C2 拒绝理由不符", str(ex0["reason"]))
    check(ex0["execute_result"] == executor.R_SKIPPED, "C2 被拒却不是 skipped",
          str(ex0["execute_result"]))
    check(ex0["verdict"] == "unknown" and ex0["ok"] is True,
          "C2 闸门拦下应判 unknown 而非 incorrect", str(ex0["verdict"]))
    check("keys_missing=" in ex0["detail"], "C2 detail 未指出缺哪些键", ex0["detail"][:80])

    after = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)
    # 这是本阶段最有价值的一条: "闸门正常工作"绝不能被记成"动作执行失败", 否则一次
    # 配置错误就能把 L2 自动执行通道压死(与脚本"删不动不算失败"的裁定同源)。
    check(after["ok"] and after["count"] == before["count"],
          "C3 被闸门拦下的动作污染了熔断计数",
          f"before={before['count']} after={after['count']}")
    skips = store.list_ledger(event=executor.EVENT_SKIP, limit=50)
    check(skips["ok"] and skips["count"] >= 1, "C3 execute_skip 台账缺失(红线②)",
          f"count={skips.get('count')}")

    os.environ[policy._ENV_OPA_MODE] = policy.MODE_OFF
    cat_off = policy.catalog()
    check(cat_off["ok"] is False and cat_off["count"] == 0, "C4 MODE_OFF 仍给出了 catalog",
          f"ok={cat_off['ok']} count={cat_off['count']}")
    check(cat_off["engine"] == policy.ENGINE_NONE, "C4 MODE_OFF 的 engine 应为 none",
          str(cat_off["engine"]))

    pl_off = planner.run_plan(persist=False, notify_on=False)
    check(pl_off["route"] == policy.L0, "C4 OPA 停用却未恒定上锁 L0", str(pl_off["route"]))
    check(pl_off["mode"] == policy.MODE_OFF, "C4 mode 未回显", str(pl_off["mode"]))
    invariant(pl_off, "C4 planner(off)")

    rev_off = review.run_review(persist=False)
    # catalog 掉线 ⇒ 数据不完整 ⇒ unknown(不敢下结论), 而不是 incorrect(那是真故障)。
    check(rev_off["catalog_ok"] is False, "C5 catalog_ok 应为 False", str(rev_off["catalog_ok"]))
    check(rev_off["verdict"] == review.V_UNKNOWN and rev_off["ok"] is True,
          "C5 catalog 掉线应判 unknown", str(rev_off["verdict"]))
    check(not rev_off["upgrades"] and not rev_off["downgrades"],
          "C5 catalog 不可用却给出了档位变更建议",
          f"up={len(rev_off['upgrades'])} down={len(rev_off['downgrades'])}")

    # 裁定④: notify_log 是不可丢的审计真值, 转发只是下游动作 ⇒ 转发关闭 = degraded,
    # 不是 pending(pending 意味着"还会重试", 而显式关闭永远不会)。
    out = notify.notify_report("# pgops demo\n\n阶段C 台账真值验证。",
                               notify_type="report_daily")
    check(out["status"] == store.NOTIFY_DEGRADED, "C6 转发关闭应落 degraded",
          f"status={out.get('status')} error={out.get('error')}")
    check(bool(out["report_id"]) and bool(out["notify_id"]), "C6 主键缺失(红线③)",
          f"report_id={out.get('report_id')!r} notify_id={out.get('notify_id')!r}")
    led = store.list_notify(status=store.NOTIFY_DEGRADED, limit=50)
    check(led["ok"] and led["count"] >= 1, "C6 台账里查不到这条 degraded",
          f"count={led.get('count')}")
    fl = notify.flush(timeout=notify.DEFAULT_TIMEOUT)
    check(fl["ok"] and fl["inflight"] == 0, "C7 转发线程未收尾", str(fl))
    print(f"  [C] fail_count={after['count']}(unchanged) route_off={pl_off['route']} "
          f"review_off={rev_off['verdict']} notify={out['status']} ledger_degraded={led['count']}")


def main() -> int:
    # isolate() 必须在 try 内: 它自己也断言(转发是否真关掉), 而门禁靠 `RESULT=` 行
    # 判定 —— 任何一处裸抛异常都会让"FAIL"退化成 traceback, 门禁读到的是空结论。
    tmp: Path | None = None
    try:
        tmp = isolate()
        print(f"pgops demo · backend={BACKEND.name} · home={tmp.name}")
        stage_a(tmp)
        stage_b(tmp)
        stage_c(tmp)
    except AssertionError as exc:
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} :: {exc}")
        return 1
    except Exception as exc:  # 非断言异常同样是 FAIL, 但只回显类名(红线⑩)
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} :: {type(exc).__name__}")
        return 1
    finally:
        # 只在 isolate() 真建出目录时清理; 用 `is not None` 而非真值判断 ——
        # `Path()` 的真值是 "." 的字符串形态, 拿它当哨兵会去删当前工作目录。
        if tmp is not None:
            with contextlib.suppress(OSError):
                for p in sorted(tmp.rglob("*"), key=lambda x: len(x.parts), reverse=True):
                    (p.unlink() if p.is_file() else p.rmdir())
                tmp.rmdir()
    print(f"RESULT=PASS CHECKS={len(CHECKS)} STAGES=3")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
