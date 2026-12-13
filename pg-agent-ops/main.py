"""主入口：调度循环 + 单次任务 + L1 审批 CLI。

用法：
  python main.py run                 # 常驻调度（nssm PgAgentOps 服务入口）
  python main.py collect             # 单次指标采集
  python main.py slow                # 单次慢SQL采集
  python main.py analyze             # 单次分析+规划（L0建议/L1工单/L2执行）
  python main.py report [--weekly]   # 生成并推送日报/周报
  python main.py selfcheck           # 守卫自检
  python main.py purge               # 留存清理
  python main.py approve <id> --operator NAME
  python main.py reject  <id> --operator NAME --reason TEXT
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime
from pathlib import Path

from config import CFG

log = logging.getLogger("pg_agent.main")


def _setup_logging():
    from logging.handlers import RotatingFileHandler
    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        log_dir = Path(CFG.PG_AGENT_HOME) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            log_dir / "pg_agent.log", maxBytes=10 * 1024 * 1024,
            backupCount=5, encoding="utf-8"))
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=handlers)


def run_loop():
    from app import analyst_agent, guard_agent, planner_agent, sensor_agent
    import report_sender

    now = time.monotonic()
    next_sensor = now
    next_slow = now
    next_analyst = now + 10
    next_guard = now + 20
    last_report_day: date | None = None
    last_purge_day: date | None = None
    log.info("调度启动 collect=%ss slow=%ss analyst=%ss report=%02d:%02d LLM=%s",
             CFG.COLLECT_INTERVAL_SEC, CFG.SLOW_SQL_INTERVAL_SEC, CFG.ANALYST_INTERVAL_SEC,
             CFG.REPORT_CRON_HOUR, CFG.REPORT_CRON_MIN, CFG.llm_enabled())
    while True:
        now = time.monotonic()
        today = date.today()
        local = datetime.now()
        try:
            if now >= next_sensor:
                sensor_agent.collect_once()
                next_sensor = now + CFG.COLLECT_INTERVAL_SEC
            if now >= next_slow:
                n = sensor_agent.collect_slow_sql()
                log.info("慢SQL快照 %s 条", n)
                next_slow = now + CFG.SLOW_SQL_INTERVAL_SEC
            if now >= next_analyst:
                analysis = analyst_agent.analyze_once()
                if analysis["issues"]:
                    planner_agent.plan_all(analysis)
                next_analyst = now + CFG.ANALYST_INTERVAL_SEC
            if now >= next_guard:
                guard_agent.selfcheck()
                next_guard = now + CFG.COLLECT_INTERVAL_SEC
            if (last_report_day != today and
                    (local.hour, local.minute) >= (CFG.REPORT_CRON_HOUR, CFG.REPORT_CRON_MIN)):
                weekly = today.weekday() == 0  # 周一附周报板块
                report = analyst_agent.generate_daily_report(today, weekly=weekly)
                report_sender.send_report(report)
                last_report_day = today
            if last_purge_day != today and local.hour >= 3:
                guard_agent.purge_retention()
                last_purge_day = today
        except Exception as e:
            from db import mask
            log.error("调度周期异常(继续运行): %s", mask(e))
        time.sleep(2)


def main():
    _setup_logging()
    parser = argparse.ArgumentParser(description="pg-agent-ops 主入口")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("collect")
    sub.add_parser("slow")
    sub.add_parser("analyze")
    p_report = sub.add_parser("report")
    p_report.add_argument("--weekly", action="store_true")
    sub.add_parser("selfcheck")
    sub.add_parser("purge")
    sub.add_parser("knowledge-init")
    p_ap = sub.add_parser("approve")
    p_ap.add_argument("audit_id", type=int)
    p_ap.add_argument("--operator", required=True)
    p_rj = sub.add_parser("reject")
    p_rj.add_argument("audit_id", type=int)
    p_rj.add_argument("--operator", required=True)
    p_rj.add_argument("--reason", required=True)
    args = parser.parse_args()

    if args.cmd == "run":
        run_loop()
        return
    if args.cmd == "collect":
        from app import sensor_agent
        print(json.dumps(sensor_agent.collect_once(), default=str, ensure_ascii=False))
    elif args.cmd == "slow":
        from app import sensor_agent
        print(json.dumps({"inserted": sensor_agent.collect_slow_sql()}))
    elif args.cmd == "analyze":
        from app import analyst_agent, planner_agent
        analysis = analyst_agent.analyze_once()
        routed = planner_agent.plan_all(analysis)
        print(json.dumps({"issues": len(analysis["issues"]), "llm_used": analysis["llm_used"],
                          "routed": routed}, ensure_ascii=False, default=str))
    elif args.cmd == "report":
        from app import analyst_agent
        import report_sender
        report = analyst_agent.generate_daily_report(weekly=args.weekly)
        sent = report_sender.send_report(report)
        print(json.dumps({"report_date": report["report_date"], "sent": sent},
                         ensure_ascii=False, default=str))
    elif args.cmd == "selfcheck":
        from app import guard_agent
        print(json.dumps(guard_agent.selfcheck(), ensure_ascii=False, default=str))
    elif args.cmd == "purge":
        from app import guard_agent
        print(json.dumps(guard_agent.purge_retention()))
    elif args.cmd == "knowledge-init":
        from knowledge_init import init_knowledge
        print(json.dumps(init_knowledge()))
    elif args.cmd == "approve":
        from app import planner_agent
        print(json.dumps(planner_agent.approve(args.audit_id, args.operator),
                         ensure_ascii=False, default=str))
    elif args.cmd == "reject":
        from app import planner_agent
        print(json.dumps(planner_agent.reject(args.audit_id, args.operator, args.reason),
                         ensure_ascii=False))


if __name__ == "__main__":
    main()