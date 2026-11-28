"""85号·采集调度器(Day7, docs/短剧榜单采集持久化落地方案.md)

以 crawl_job 表为单一事实源: 按 cron_expr 注册 APScheduler 任务, 执行时回写
status / last_run_at / error_msg / next_run_at; 每次运行追加一行 crawl_run
台账(drama85_runlog), 连续失败 ≥2 次打印告警。

任务映射:
  share_pool_8510 → persist_once()(内部同时拉 8510+8511 双端点, 一次覆盖两行
                    crawl_job——8511 行为伴随记录, 不单独注册防双跑)
  xinbang         → 文章页采集(周榜, URL 从 crawl_job 读取, 换期只需改表)
  dataeye/kuaishou→ 媒体图文榜(月/按期, URL 从 crawl_job 读取)
  maoyan(skipped 终局) / huitun(pending 阻塞) → 不注册

用法:
  python drama85_scheduler.py --list              # 查看调度表(不启动)
  python drama85_scheduler.py --trigger kuaishou  # 手动触发一次(验收: 任务可手动触发)
  python drama85_scheduler.py --daemon            # 守护运行(阻塞)
"""
from __future__ import annotations

import argparse
import io
import sys
from datetime import datetime

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

import drama85_runlog as runlog
from db import get_session
from models import CrawlJob

# 连续失败次数由 drama85_runlog.fail_streak(source) 从台账尾序推得(B1) ——
# 原先的进程内 FAIL_STREAK dict 进程重启即清零, 告警阈值形同虚设
ALARM_THRESHOLD = runlog.FAIL_STREAK_ALARM   # 阈值单一真值源在台账层(B2 check 同源)

# 结构化列表页源(SSR 表格/卡片, 需原始 HTML 解析); 叙事文章页(dataeye/kuaishou)用纯文本
HTML_BOARD_SOURCES = frozenset({
    "duanjubaike", "rebang_baidu", "djtj7", "djgc",
    "sdc", "sdc_global", "sdc_ai", "sdc_actors",
})
MEDIA_SOURCES = HTML_BOARD_SOURCES | {"dataeye", "kuaishou"}


# ---------- 任务执行体 ----------

def _run_share_pool() -> tuple[str, dict, str | None]:
    """返回 (人读消息, 台账计数, 统计周期)。share 池是日快照, 无期次概念。"""
    from drama85_persist_worker import persist_once
    st = persist_once()
    # persist_once 的 stat 键名是 snapshots(不是 snap_new), 映射到台账列时改名
    counts = {"items": st["items"], "snap_new": st["snapshots"],
              "snap_dup": st["snap_dup"]}
    msg = (f"items={st['items']} new={st['new']} "
           f"merged={st['merged']} snap_new={st['snapshots']}")
    return msg, counts, None


def _run_xinbang(url: str) -> tuple[str, dict, str | None]:
    """返回 (人读消息, 台账计数, 统计周期)。period 由 persist() fail-closed 解析。"""
    from drama85_xinbang_crawler import fetch_article, persist
    page = fetch_article(url)
    st = persist(url, page)
    # text_entries/ocr_names 是 int 计数器(不是 list), 必须直接相加而非 len()
    counts = {"items": st["text_entries"] + st["ocr_names"],
              "snap_new": st["snap_new"], "snap_dup": st["snap_dup"],
              "linked": st["linked"], "unlinked": st["unlinked"]}
    return f"period={st['period']} snap_new={st['snap_new']}", counts, st["period"]


def _run_media(source: str, url: str) -> tuple[str, dict, str | None]:
    """返回 (人读消息, 台账计数, 统计周期)。media 的 stat 五键与台账列完全对齐。"""
    from drama85_media_crawler import fetch_html, fetch_text, persist
    # 结构化列表页(聚合榜)用原始 HTML; 叙事文章页用纯文本(与 CLI --once 约定一致)
    text = (fetch_html if source in HTML_BOARD_SOURCES else fetch_text)(url)
    st = persist(source, url, text)
    counts = {k: st[k] for k in ("items", "snap_new", "snap_dup",
                                 "linked", "unlinked")}
    msg = (f"snap_new={st['snap_new']} linked={st['linked']} "
           f"unlinked={st['unlinked']}")
    return msg, counts, st["period"]


def execute(source: str) -> None:
    """执行一个任务, 回写 crawl_job 并追加 crawl_run 台账; 连续失败告警。"""
    started = datetime.now().isoformat(timespec="seconds")
    with get_session() as s:
        job = s.execute(select(CrawlJob).where(CrawlJob.source == source)).scalar_one_or_none()
        if job is None or job.status == "skipped" or "TBD" in job.url:
            why = "no job / terminal / TBD url"
            print(f"[{source}] skip ({why})")
            runlog.record(source, job.url if job is not None else None,
                          "skipped", detail=why, started_at=started)
            return
        url = job.url
    try:
        if source == "share_pool_8510":
            # 台账由 persist_once() 按端点逐行记(8510/8511 各一行, 含半失败态)。
            # 调度层不得再记: 同 source 多出一行 success 会冲掉 fail_streak,
            # 使「8510 拉取失败但 8511 成功」的连败告警形同虚设。
            msg, _counts, _period = _run_share_pool()
            _mark(source, "success", msg)
            _mark("share_pool_8511", "success", "伴随 8510 同轮执行")
        elif source == "xinbang":
            msg, counts, period = _run_xinbang(url)
            _mark(source, "success", msg)
            runlog.record(source, url, "success", counts=counts,
                          period=period, detail=msg, started_at=started)
        elif source in MEDIA_SOURCES:
            msg, counts, period = _run_media(source, url)
            _mark(source, "success", msg)
            runlog.record(source, url, "success", counts=counts,
                          period=period, detail=msg, started_at=started)
        else:
            _mark(source, "skipped", "无注册处理器")
            runlog.record(source, url, "skipped", detail="无注册处理器",
                          started_at=started)
            return
        print(f"[{source}] OK {msg}")
    except Exception as e:
        err = f"{type(e).__name__}: {str(e)[:200]}"
        _mark(source, "failed", err)
        runlog.record(source, url, "failed", error_code=type(e).__name__,
                      detail=err, started_at=started)
        streak = runlog.fail_streak(source)
        print(f"[{source}] FAIL({streak}) {err}")
        if streak >= ALARM_THRESHOLD:
            print(f"!!!! 告警: {source} 连续失败 {streak} 次 !!!!")


def _mark(source: str, status: str, msg: str) -> None:
    with get_session() as s:
        job = s.execute(select(CrawlJob).where(CrawlJob.source == source)).scalar_one_or_none()
        if job is None:
            return
        job.status = status
        job.last_run_at = datetime.now()
        job.error_msg = None if status == "success" else msg


# ---------- 调度表 ----------

def load_jobs(sched: BlockingScheduler | None) -> list[tuple]:
    """读 crawl_job 可调度行; sched 非空则注册。返回 (source, cron, next_run) 列表。"""
    rows = []
    with get_session() as s:
        jobs = s.execute(select(CrawlJob)).scalars().all()
    for job in jobs:
        if job.status == "skipped" or not job.cron_expr or "TBD" in job.url \
                or job.source == "share_pool_8511":      # 8511 伴随 8510 同轮, 不单注册
            continue
        if sched is not None:
            sched.add_job(execute, CronTrigger.from_crontab(job.cron_expr),
                          id=job.source, args=[job.source], name=job.source,
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
        rows.append((job.source, job.cron_expr))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description="85号 采集调度器(crawl_job 驱动)")
    ap.add_argument("--list", action="store_true", help="查看调度表")
    ap.add_argument("--trigger", help="手动触发一次指定 source")
    ap.add_argument("--daemon", action="store_true", help="守护运行")
    args = ap.parse_args()

    if not (args.list or args.trigger or args.daemon):
        ap.print_help()
        raise SystemExit(2)                # 用法错 2(与 persist_worker/matcher 同形)
    if args.list:
        for source, cron in load_jobs(None):
            print("  %-16s %s" % (source, cron))
        return
    if args.trigger:
        execute(args.trigger)
        return
    if args.daemon:
        sched = BlockingScheduler(timezone="Asia/Shanghai")
        rows = load_jobs(sched)
        now = datetime.now()
        nxt: dict[str, datetime] = {}
        for source, cron in rows:
            nft = sched.get_job(source).trigger.get_next_fire_time(None, now)
            nxt[source] = nft
            print("scheduled %-16s %-12s next=%s" % (
                source, cron, nft.strftime("%m-%d %H:%M") if nft else "?"))
        with get_session() as s:
            for job_src, _ in rows:
                j = s.execute(select(CrawlJob).where(CrawlJob.source == job_src)).scalar_one_or_none()
                if j is not None and nxt.get(job_src) is not None:
                    j.next_run_at = nxt[job_src]
        print("scheduler_daemon_up jobs=%d" % len(rows))
        try:
            sched.start()
        except (KeyboardInterrupt, SystemExit):
            print("scheduler_down")


if __name__ == "__main__":
    main()
