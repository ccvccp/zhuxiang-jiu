"""报告推送：日报/周报 → 钉钉（经 ding-notify）+ 邮件（SMTP 配置时）。"""
from __future__ import annotations

import logging
import smtplib
from email.header import Header
from email.mime.text import MIMEText

import db
from config import CFG
from notify import client as notify_client

log = logging.getLogger("pg_agent.report_sender")


def send_report(report: dict) -> dict:
    day = report["report_date"]
    out = notify_client.send("DAILY_REPORT", f"PG运维日报 {day}", report["content_md"])
    result = {"ding": out}
    if CFG.SMTP_SERVER and CFG.SMTP_USER and CFG.SMTP_PASS and CFG.SMTP_RECEIVER:
        try:
            msg = MIMEText(report["content_md"], "plain", "utf-8")
            msg["Subject"] = Header(f"竹香酒 PG 运维日报 {day}", "utf-8")
            msg["From"] = CFG.SMTP_USER
            msg["To"] = CFG.SMTP_RECEIVER
            with smtplib.SMTP_SSL(CFG.SMTP_SERVER, CFG.SMTP_PORT, timeout=30) as smtp:
                smtp.login(CFG.SMTP_USER, CFG.SMTP_PASS)
                smtp.sendmail(CFG.SMTP_USER, [CFG.SMTP_RECEIVER], msg.as_string())
            result["mail"] = "success"
        except Exception as e:
            log.error("日报邮件发送失败: %s", db.mask(e))
            result["mail"] = f"failed: {db.mask(str(e))[:200]}"
    else:
        result["mail"] = "skipped (SMTP 未配置)"
    return result