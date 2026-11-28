"""85号·批次 B2 采集台账巡检测试

覆盖面:
  - 六类告警码各自点亮与静默边界(FAIL_STREAK / PARSE_ZERO / LINK_LOW /
    STALE / SCHEMA_DRIFT / SNAP_MISS)
  - None 与 0 严格区分: 契约源无 items 列不得被误报 PARSE_ZERO
  - 阈值边界: LINK_MIN_TOTAL 样本下限 / LINK_MIN_RATIO 用 < 而非 <=
  - check() 只读性、RunLogUnavailable 不被吞、退出码契约 0/1/2
  - main() 的人读与 --json 双输出口径、--no-schema 跳过探测
  - _probe_schema 的四种不可判定形态一律告警(fail-closed, 安全硬规则强制项③),
    但 detail 如实写「无法判定」不谎报「结构漂移」
  - 子进程形态: 参数列表 + sys.executable + 无 shell=True(安全硬规则禁止项③)

本机 MySQL 未起: 绝大多数用例走 check(schema=False) 离线跑; SCHEMA_DRIFT 用
替身驱动; 唯一真起子进程的一例刻意指向不可达端口, 验的正是 fail-closed。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import drama85_runlog as rl

BACKEND = Path(__file__).resolve().parent
# 不带口令: 安全硬规则禁止项②不允许测试夹具里出现密码字面量;
# 端口 1 恒不可达, 足以驱动 fail-closed 分支(与 B4 同名常量同口径)
UNREACHABLE_URL = "mysql+pymysql://root@127.0.0.1:1/nodb"


# ---------- 夹具与写实手法 ----------

@pytest.fixture()
def runlog_db(tmp_path, monkeypatch):
    """每例一个独立台账库。

    runlog_path() 每次调用都重读环境变量(不是模块级常量) ⇒ import 之后再
    setenv 也生效, 无需关心导入顺序。
    """
    p = tmp_path / "t.sqlite3"
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(p))
    return p


@pytest.fixture()
def green_pool(runlog_db):
    """共享池两源各落一条当日 success —— 绿基线。

    check() 恒遍历 SHARE_POOL_SOURCES(即使从未跑过也要判 SNAP_MISS),
    不先喂绿就会带出两条 SNAP_MISS, 淹没被测告警。
    """
    for src in rl.SHARE_POOL_SOURCES:
        rl.record(src, f"https://example.test/{src}", "success",
                  counts={"snap_new": 3, "snap_dup": 1})
    return runlog_db


def _backdate(db_path, hours=30.0, source=None):
    """把台账行的 finished_at 整体回拨 hours 小时。

    record() 的 finished_at 恒等于它自己算的 now, 造不出「过去时间」样本;
    STALE/SNAP_MISS 的边界只能直接改库(写实手法, 不碰生产模块属性)。
    isoformat(timespec="seconds") 与 record() 同形态 ⇒ _hours_since 可解析;
    回拨后 today 前缀不再匹配 ⇒ 天然驱动 SNAP_MISS。
    """
    stamp = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    conn = sqlite3.connect(str(db_path))
    try:
        if source is None:
            conn.execute("UPDATE crawl_run SET finished_at = ?", (stamp,))
        else:
            conn.execute("UPDATE crawl_run SET finished_at = ? WHERE source = ?",
                         (stamp, source))
        conn.commit()
    finally:
        conn.close()


def _fake_run(monkeypatch, returncode, stdout="", stderr=""):
    """替掉 rl.subprocess: 让 _probe_schema 的子进程面离线可判。

    只 patch 模块属性不动全局 subprocess(防污染同进程其他用例);
    生产代码仅消费 returncode 与 stdout ⇒ SimpleNamespace 足够, 不引假 Popen。
    返回 calls 供「参数列表 / 无 shell」形态断言。
    """
    calls = []

    def _run(cmd, **kw):
        calls.append((cmd, kw))
        return types.SimpleNamespace(returncode=returncode, stdout=stdout,
                                     stderr=stderr)

    monkeypatch.setattr(rl, "subprocess", types.SimpleNamespace(
        run=_run, SubprocessError=subprocess.SubprocessError))
    return calls


def _raising_run(monkeypatch, exc):
    """让 rl.subprocess.run 抛异常, 驱动 except (OSError, SubprocessError) 半边。"""
    def _run(cmd, **kw):
        raise exc

    monkeypatch.setattr(rl, "subprocess", types.SimpleNamespace(
        run=_run, SubprocessError=subprocess.SubprocessError))


# ---------- 绿基线与源集合 ----------

def test_all_green_with_fresh_share_pool(green_pool):
    """当日共享池有成功行 ⇒ 无告警、退出码 0。"""
    assert rl.check(schema=False) == ([], 0)


def test_empty_ledger_reports_both_share_pool_sources(runlog_db):
    """空台账不许假绿: 共享池两源当日无成功行, 各报一条 SNAP_MISS。

    钉死「新装机器首日巡检」口径 —— sources() 为空时仍要遍历
    SHARE_POOL_SOURCES, 否则会返回全绿。
    """
    rows, code = rl.check(schema=False)
    assert code == 1
    assert [(r["code"], r["source"]) for r in rows] == [
        ("SNAP_MISS", s) for s in sorted(rl.SHARE_POOL_SOURCES)]


def test_non_share_source_joins_green_baseline(green_pool):
    """非共享池源有当日成功行且比率样本不足 ⇒ 仍全绿。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 5, "linked": 4, "unlinked": 1})
    assert rl.check(schema=False) == ([], 0)


# ---------- PARSE_ZERO ----------

def test_parse_zero_on_zero_items(green_pool):
    """最近一次成功解析出 0 条 ⇒ 疑选择器失效, 且 detail 带 run_id 可回溯。"""
    rid = rl.record("xinbang", "https://example.test/xinbang", "success",
                    counts={"items": 0})
    rows, code = rl.check(schema=False)
    assert code == 1
    assert len(rows) == 1
    assert rows[0]["code"] == "PARSE_ZERO"
    assert rows[0]["source"] == "xinbang"
    assert f"run_id={rid}" in rows[0]["detail"]


def test_parse_zero_not_raised_when_items_column_is_null(green_pool):
    """None 是「没这项数据」不是 0: 契约源无 items 列不得被误报。"""
    rl.record("duanjubaike", "https://example.test/djb", "success",
              detail="契约源无 items 列")
    assert rl.check(schema=False) == ([], 0)


# ---------- LINK_LOW ----------

def test_link_low_when_ratio_below_floor(green_pool):
    """样本足且关联率低于下限 ⇒ 报 LINK_LOW, detail 带分子/分母。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 5, "linked": 2, "unlinked": 18})
    rows, code = rl.check(schema=False)
    assert code == 1
    assert len(rows) == 1
    assert rows[0]["code"] == "LINK_LOW"
    assert "2/20" in rows[0]["detail"]


@pytest.mark.parametrize("counts", [
    {"items": 4, "linked": 1, "unlinked": 3},    # total=4 < LINK_MIN_TOTAL 样本不足
    {"items": 10, "linked": 8, "unlinked": 2},   # 0.8 远高于下限
    {"items": 5, "linked": 1},                   # unlinked 缺项 ⇒ 双闸门拦住
    {"items": 5, "unlinked": 19},                # linked 缺项 ⇒ 双闸门拦住
    {"items": 10, "linked": 5, "unlinked": 5},   # 比率恰等 0.5 ⇒ 用 < 不用 <=
])
def test_link_low_silent_cases(green_pool, counts):
    """LINK_LOW 的五种静默形态: 样本不足 / 比率达标 / 任一列缺项 / 比率恰等阈值。"""
    rl.record("xinbang", "https://example.test/xinbang", "success", counts=counts)
    assert rl.check(schema=False) == ([], 0)


# ---------- FAIL_STREAK ----------

def test_fail_streak_alarm_on_consecutive_failures(green_pool):
    """连败次数达阈值 ⇒ 报警, 且与 fail_streak() 单一真值源一致。"""
    for _ in range(rl.FAIL_STREAK_ALARM):
        rl.record("kuaishou", "https://example.test/ks", "failed",
                  error_code="RuntimeError", detail="boom")
    rows, code = rl.check(schema=False)
    assert code == 1
    assert len(rows) == 1
    assert rows[0]["code"] == "FAIL_STREAK"
    assert f"连续失败 {rl.FAIL_STREAK_ALARM} 次" in rows[0]["detail"]
    assert rl.fail_streak("kuaishou") == rl.FAIL_STREAK_ALARM


def test_single_failure_below_threshold_is_silent(green_pool):
    """单次失败未达阈值 ⇒ 不报(避免抖动噪音)。"""
    rl.record("kuaishou", "https://example.test/ks", "failed", detail="boom")
    assert rl.check(schema=False) == ([], 0)


def test_fail_streak_reset_by_success(green_pool):
    """中间夹一次成功 ⇒ 连败被打断, 尾序 streak 回到 1。"""
    url = "https://example.test/xinbang"
    rl.record("xinbang", url, "failed", detail="boom")
    rl.record("xinbang", url, "success", counts={"items": 3})
    rl.record("xinbang", url, "failed", detail="boom")
    assert rl.check(schema=False)[0] == []


def test_skipped_rows_do_not_count_toward_fail_streak(green_pool):
    """skipped 也打断连败: 它是「本轮不该跑」的终局态, 不是失败。"""
    url = "https://example.test/maoyan"
    rl.record("maoyan", url, "failed", detail="boom")
    rl.record("maoyan", url, "skipped", detail="terminal")
    rl.record("maoyan", url, "failed", detail="boom")
    assert rl.fail_streak("maoyan") == 1
    assert rl.check(schema=False) == ([], 0)


# ---------- STALE ----------

def test_stale_alarm_when_last_run_older_than_threshold(green_pool):
    """尾行距今超阈值 ⇒ 断流告警。只断码不断小时数(依赖真实墙钟)。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 4})
    _backdate(green_pool, hours=rl.STALE_HOURS + 4, source="xinbang")
    rows, code = rl.check(schema=False)
    assert code == 1
    assert len(rows) == 1
    assert rows[0]["code"] == "STALE"
    assert rows[0]["source"] == "xinbang"


def test_stale_silent_when_run_is_fresh(green_pool):
    """刚跑过 ⇒ 不报 STALE。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 4})
    assert rl.check(schema=False) == ([], 0)


# ---------- SNAP_MISS ----------

def test_snap_miss_when_share_pool_only_failed_today(runlog_db):
    """当日只有失败行 ⇒ 快照断供。且不得连带误报 STALE/FAIL_STREAK。

    尾序 [failed(now), success(48h前)]: rows[0] 是 now ⇒ STALE 不触发;
    streak=1 ⇒ FAIL_STREAK 不触发; 计数列全 None ⇒ PARSE_ZERO/LINK_LOW 不触发。
    """
    for src in rl.SHARE_POOL_SOURCES:
        rl.record(src, f"https://example.test/{src}", "success",
                  counts={"snap_new": 1})
    _backdate(runlog_db, hours=48)
    for src in rl.SHARE_POOL_SOURCES:
        rl.record(src, f"https://example.test/{src}", "failed", detail="boom")
    rows, code = rl.check(schema=False)
    assert code == 1
    assert [r["code"] for r in rows] == ["SNAP_MISS", "SNAP_MISS"]


def test_snap_miss_not_raised_for_non_share_sources(green_pool):
    """SNAP_MISS 只判共享池: 非日更快照源当日无行不构成断供事实。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 2})
    _backdate(green_pool, hours=1, source="xinbang")
    assert rl.check(schema=False)[0] == []


# ---------- check() 只读性与异常传播 ----------

def test_check_is_read_only(runlog_db):
    """巡检全程只读: 不得往台账里追加任何行。"""
    rl.record("xinbang", "https://example.test/xinbang", "failed", detail="boom")
    before = len(rl.recent(limit=1000))
    rl.check(schema=False)
    assert len(rl.recent(limit=1000)) == before


def test_check_propagates_runlog_unavailable(tmp_path, monkeypatch):
    """台账库打不开时 check() 必须抛, 不得把故障吞成全绿(强制项③)。"""
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(tmp_path))   # 指向目录
    with pytest.raises(rl.RunLogUnavailable):
        rl.check(schema=False)


# ---------- main() 退出码与输出口径 ----------

def test_main_exit_zero_when_all_green(green_pool, capsys):
    assert rl.main(["--no-schema"]) == 0
    assert "alarms=0 RESULT=OK" in capsys.readouterr().out


def test_main_exit_one_when_alarmed(green_pool, capsys):
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 0})
    assert rl.main(["--no-schema"]) == 1
    out = capsys.readouterr().out
    assert "ALARM PARSE_ZERO source=xinbang" in out
    assert "RESULT=ALARM" in out


def test_main_exit_two_when_runlog_unavailable(tmp_path, monkeypatch, capsys):
    """台账库不可用归 2, 与全仓 CLI「用法错/不可判定 = 2」同形。"""
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(tmp_path))   # 指向目录
    assert rl.main(["--no-schema"]) == 2
    assert "RUNLOG_UNAVAILABLE" in capsys.readouterr().out


def test_main_json_output_is_parsable(green_pool, capsys):
    """--json 首行必须是可解析的告警数组, 末行仍是人读汇总行。"""
    rl.record("xinbang", "https://example.test/xinbang", "success",
              counts={"items": 0})
    assert rl.main(["--no-schema", "--json"]) == 1
    lines = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(lines[0])
    assert isinstance(payload, list)
    assert [r["code"] for r in payload] == ["PARSE_ZERO"]
    assert set(payload[0]) == {"code", "source", "detail"}
    assert lines[-1] == "alarms=1 RESULT=ALARM"


# ---------- schema 探测开关 ----------

def test_no_schema_flag_skips_probe(green_pool, monkeypatch):
    """--no-schema 下绝不起子进程(本机无 MySQL 时的逃生口)。"""
    monkeypatch.setattr(
        rl, "_probe_schema",
        lambda: pytest.fail("--no-schema 下不该探测结构漂移"))
    assert rl.main(["--no-schema"]) == 0


def test_check_probes_schema_by_default(green_pool, monkeypatch):
    """默认必须探测: 不探就等于把结构漂移这一类告警静默掉。"""
    called = []

    def _none():
        called.append(1)
        return None

    monkeypatch.setattr(rl, "_probe_schema", _none)
    assert rl.check() == ([], 0)
    assert called == [1]


def test_check_appends_probe_alarm(green_pool, monkeypatch):
    """探测结果非 None 时并入告警行, 且把退出码顶到 1。"""
    drift = {"code": "SCHEMA_DRIFT", "source": "schema", "detail": "exit=1 结构漂移"}
    monkeypatch.setattr(rl, "_probe_schema", lambda: dict(drift))
    rows, code = rl.check()
    assert code == 1
    assert rows == [drift]


# ---------- _probe_schema 六形态 ----------

def test_probe_schema_ok_returns_none(monkeypatch):
    """子进程 exit=0 ⇒ 无漂移, 返回 None 而不是空告警。"""
    _fake_run(monkeypatch, 0, "schema_version=2 drift=none RESULT=OK")
    assert rl._probe_schema() is None


def test_probe_schema_drift_uses_stdout_tail(monkeypatch):
    """exit=1 ⇒ 确有漂移, detail 取 stdout 末行(最有信息量的一行)。"""
    _fake_run(monkeypatch, 1, "schema_version=1 target=2\ndrift=2 RESULT=DRIFT")
    r = rl._probe_schema()
    assert r["code"] == "SCHEMA_DRIFT"
    assert r["source"] == "schema"
    assert "exit=1 结构漂移" in r["detail"]
    assert r["detail"].endswith("RESULT=DRIFT")


def test_probe_schema_unreachable_exit_is_still_alarm(monkeypatch):
    """exit=2(不可判定)同样告警, 但如实写「无法判定」不谎报「结构漂移」。"""
    _fake_run(monkeypatch, 2, "")
    r = rl._probe_schema()
    assert "exit=2" in r["detail"]
    assert "无法判定" in r["detail"]
    assert "结构漂移" not in r["detail"]


def test_probe_schema_oserror(monkeypatch):
    """起不来(OSError)⇒ 告警并带异常类型名, 不带堆栈(强制项⑩)。"""
    _raising_run(monkeypatch, OSError("exec failed"))
    assert "探测起不来, 无法判定: OSError" in rl._probe_schema()["detail"]


def test_probe_schema_timeout(monkeypatch):
    """超时属 SubprocessError 半边: 内部要连 MySQL, 挂住时必须能收场。"""
    _raising_run(monkeypatch, subprocess.TimeoutExpired(cmd="x", timeout=1))
    r = rl._probe_schema()
    assert "探测起不来, 无法判定: TimeoutExpired" in r["detail"]


def test_probe_schema_missing_script(monkeypatch):
    """迁移脚本缺失 ⇒ 不可判定也要告警, 不许静默放行。"""
    monkeypatch.setattr(rl, "_SCHEMA_SCRIPT", "drama85_不存在的脚本.py")
    r = rl._probe_schema()
    assert r["code"] == "SCHEMA_DRIFT"
    assert "缺失, 无法判定" in r["detail"]


def test_probe_schema_detail_is_bounded(monkeypatch):
    """stdout 末行按 160 字截断: 告警行要能进日志/群消息, 不许无限膨胀。"""
    _fake_run(monkeypatch, 1, "RESULT=DRIFT\n" + "长" * 5000)
    detail = rl._probe_schema()["detail"]
    assert len(detail) <= len("exit=1 结构漂移 | ") + 160
    assert "长" * 160 in detail
    assert "长" * 161 not in detail


def test_probe_schema_uses_arg_list_without_shell(monkeypatch):
    """子进程形态钉死: 参数列表 + 同解释器 + 无 shell=True(禁止项③)。"""
    calls = _fake_run(monkeypatch, 0)
    rl._probe_schema()          # 替身只记录不驱动: 必须真调一次才会有调用留痕
    cmd, kw = calls[0]
    assert isinstance(cmd, list)
    assert cmd[0] == sys.executable
    assert Path(cmd[1]).name == rl._SCHEMA_SCRIPT
    assert cmd[2:] == ["--check"]
    assert "shell" not in kw
    assert kw["timeout"] == rl._SCHEMA_TIMEOUT


def test_probe_schema_real_subprocess_fail_closed(monkeypatch):
    """真起子进程(不替 subprocess.run): MySQL 不可达必须点亮 SCHEMA_DRIFT。

    端口 1 恒不可达且连接串不带口令(禁止项②) ⇒ 验的是 fail-closed, 不是连通性。
    db._load_env_var 环境变量优先 ⇒ setenv 能覆盖 backend/.env。
    退出码 2 = 生产代码明写的「MySQL 不可达」; 但若本机连 SQLAlchemy 的 pymysql
    方言都缺失, 脚本会在 import db 时以 1 崩掉 —— 两种都不是 0, 巡检都不得放行,
    故只钉「非 0 且必告警」, 不钉具体码。
    """
    monkeypatch.setenv("DRAMA85_DB_URL", UNREACHABLE_URL)
    r = rl._probe_schema()
    assert r is not None
    assert r["code"] == "SCHEMA_DRIFT"
    assert r["source"] == "schema"
    assert r["detail"].startswith("exit=")
    assert not r["detail"].startswith("exit=0")


# ---------- 综合 ----------

def test_all_six_alarm_codes_can_light_up_in_one_pass(runlog_db, monkeypatch):
    """一轮巡检点亮全部六类, 且输出顺序严格等于 ALARM_CODES 声明序。

    xinbang 一源同时凑出四类(连败 + 断流 + 零解析 + 低关联);
    share_pool_8511 喂当日成功行 ⇒ 不报; share_pool_8510 一行不落 ⇒ SNAP_MISS;
    SCHEMA_DRIFT 用替身注入, 避免依赖本机 MySQL。
    """
    url = "https://example.test/xinbang"
    rl.record("xinbang", url, "success",
              counts={"items": 0, "linked": 2, "unlinked": 18})
    rl.record("xinbang", url, "failed", detail="boom")
    rl.record("xinbang", url, "failed", detail="boom")
    _backdate(runlog_db, hours=rl.STALE_HOURS + 4, source="xinbang")
    rl.record("share_pool_8511", "https://example.test/8511", "success",
              counts={"snap_new": 3})
    monkeypatch.setattr(rl, "_probe_schema", lambda: {
        "code": "SCHEMA_DRIFT", "source": "schema", "detail": "exit=1 结构漂移"})

    rows, code = rl.check()
    assert code == 1
    assert len(rows) == len(rl.ALARM_CODES)
    assert {r["code"] for r in rows} == set(rl.ALARM_CODES)
    assert [r["code"] for r in rows] == list(rl.ALARM_CODES)


def test_limit_shrinks_fail_streak_window(green_pool):
    """limit 必须真透传到 recent(): 窗口收到 1 行时连败判定看不见第二行。"""
    for _ in range(2):
        rl.record("kuaishou", "https://example.test/ks", "failed", detail="boom")
    assert [r["code"] for r in rl.check(limit=1, schema=False)[0]] == []
    assert [r["code"] for r in rl.check(limit=50, schema=False)[0]] == ["FAIL_STREAK"]


def test_scheduler_threshold_single_source_of_truth():
    """阈值单一真值源: 调度器复用台账层常量, 不许各写一份数字。

    子进程导入以隔离其顶层 sys.stdout 改写(会永久劫持当前进程的 stdout,
    且在 capsys 环境下 sys.stdout 可能没有 .buffer 而抛 AttributeError);
    用唯一标记行做成员判定而非取末行 —— 子进程里 db.py 的 logging 输出与
    stdout 重包装可能错序, 末行不可靠。
    """
    code = ("import drama85_runlog as rl, drama85_scheduler as s;"
            "print('THRESHOLD_MARK', s.ALARM_THRESHOLD == rl.FAIL_STREAK_ALARM,"
            " s.ALARM_THRESHOLD)")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=120, cwd=str(BACKEND))
    if proc.returncode != 0:
        pytest.skip(f"调度器不可导入(apscheduler/pymysql 缺失等): "
                    f"{proc.stderr.strip()[:160]}")
    lines = proc.stdout.strip().splitlines()
    assert f"THRESHOLD_MARK True {rl.FAIL_STREAK_ALARM}" in lines
