"""PG 运维自治回路 · 白名单动作脚本 `disk_clean_logs`(清理过期日志与临时文件)

与 Executor 的契约(逐字对应, 改一处就得改另一处)
------------------------------------------------------------------
    入参   `pgops_executor_service._argv` 只给三个词: `--action`、`--runbook-id`、
           `--dry-run`。**没有别的**: evidence/cause/trigger 等自由文本一律不进
           argv(硬规则③的注入面从结构上关掉), 所以本脚本也刻意不接受任何
           "路径参数" —— 要清理哪儿只能来自本文件的白名单与环境变量, 不能来自
           调用方传进来的字符串。
    工作目录  Executor 传 `cwd=store.home()`(仓根), 故 root 默认取 `Path.cwd()`。
    出参   stdout **最后一行**是一个 JSON 对象(`_parse_payload` 从后往前找第一行
           以 `{` 开头 `}` 结尾且能 `json.loads` 的行), 必须含 `summary` 键。
    退出码 0 = 成功; 非 0 一律被记成 `failed` ⇒ verdict=incorrect ⇒ **进熔断计数**。

为什么"删不动"不算失败, 而"一个都没删掉"算
------------------------------------------------------------------
    Windows 上正在被进程持有的日志文件 unlink 会抛 PermissionError, 这是环境状态
    而不是动作缺陷。若把它记成非 0 退出, 就会在熔断窗口里攒出 incorrect 计数,
    于是一个"日志正被写"的常态把 L2 自动执行通道压死 —— 与 Executor 侧"闸门拦下
    不记 execute"的裁定同源。故: 单个文件删失败只计入 `errors` 并照常退出 0;
    但 `matched > 0 且 deleted == 0`(有活干却一点没干成)退出 EXIT_NOEFFECT。

为什么白名单是**精确相对路径**而不是目录名
------------------------------------------------------------------
    仓根下真实存在的日志目录是 `.trae/logs`; 而 `.git/logs` 也叫 logs —— 那是 git
    的 reflog, 删掉不可逆且会破坏 `git reflog`/`git reset` 的兜底能力。按目录名
    匹配(`name == "logs"`)会把它一起收进来。故只认从 root 起算的相对路径全串,
    并额外过一道 FORBIDDEN_PARTS(路径任一段命中即跳过): 后者在运维用
    `PGOPS_CLEAN_DIRS` 自行扩白名单时才可能触发, 但后果是删掉 PG 数据目录
    (pg_wal/base/global)这种不可恢复的事, 值这一层。

红线对齐
------------------------------------------------------------------
    ① 不读文件内容, 输出里不含文件名(只有目录级计数), 故日志正文与其中的敏感
      串既不进 stdout 也不进台账。
    ② 静默失败不存在: 每一类跳过都有计数与原因, 全部回显在 payload 里。
    ③ 关键字段任何路径非空: payload 键集恒为 PAYLOAD_KEYS, 连 EXIT_USAGE 这种
      "还没开始干活"的出口也照样输出一行合法 JSON。
    ⑧ 路径穿越: 每个候选目录 `resolve()` 后必须仍在 root 之内, 且符号链接一律
      不跟随(`is_symlink()` 即跳过)—— 一个指向 /etc 的软链不该借清理动作落地。
    ⑩ 不外泄内部细节: 异常只回显类名, 不回显绝对路径。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

#: 本脚本只实现 PLAYBOOK 里登记过的这一个动作。别的 action_key 传进来一律拒:
#: "脚本能干的事"必须窄于"PLAYBOOK 登记的事", 不能反过来。
ACTION_KEY = "disk_clean_logs"

EXIT_OK = 0
EXIT_USAGE = 2       # 参数缺失/非法(调用方拼错 argv)
EXIT_ACTION = 3      # 传进来一个本脚本不实现的 action_key
EXIT_ROOT = 4        # 根目录不存在或不是目录
EXIT_CONFIG = 5      # 保留期等配置不可解析
EXIT_NOEFFECT = 6    # 有匹配项但一个都没删成(非干跑)

#: 保留期(天)。默认 14: 短于一个"周报 + 回溯一周"的运维节奏就会让排查失去现场。
ENV_ROOT = "PGOPS_CLEAN_ROOT"
ENV_DIRS = "PGOPS_CLEAN_DIRS"
ENV_RETENTION = "PGOPS_CLEAN_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 14.0
MIN_RETENTION_DAYS = 1.0
MAX_RETENTION_DAYS = 3650.0

#: 允许清理的目录(root 起算的 posix 相对路径, 全串匹配)。
#: 刻意不含 `__pycache__` / `.pytest_cache`: 它们可再生但属构建产物, 清它们对
#: "磁盘占用 >= 90%"这个触发条件的贡献远小于日志, 却会在测试跑到一半时把缓存抽掉。
ALLOW_RELPATHS = (".trae/logs", "logs", "tmp", ".screenshots/.tmp")

#: 路径任一段命中即拒。见模块 docstring「为什么白名单是精确相对路径」。
FORBIDDEN_PARTS = frozenset({
    ".git", ".venv", "venv", "env", "node_modules", "site-packages", ".deps",
    "pgdata", "pg_wal", "pg_xlog", "pg_replslot", "pg_stat_tmp", "base", "global",
})

#: 只删"看起来是日志/临时文件"的名字。轮转后缀(`.log.1`、`.log.2026-11-06`)与
#: 压缩归档(`.gz`)一并覆盖 —— 它们通常是占空间的大头。
_NAME_RE = re.compile(
    r"\.(log|tmp|bak|old|out)(\.\d{4}-\d{2}-\d{2}|\.\d+)?(\.gz)?$", re.IGNORECASE)

MAX_REPORT_DIRS = 12
MAX_SUMMARY = 300

PAYLOAD_KEYS = ("action", "runbook_id", "dry_run", "root_exists", "retention_days",
                "cutoff", "dirs_scanned", "files_scanned", "matched", "deleted",
                "errors", "freed_bytes", "disk_total_bytes", "disk_free_bytes",
                "disk_used_pct_before", "disk_used_pct_after", "by_dir", "skipped",
                "summary")


# ------------------------------------------------------------------ 配置读取
def env_root() -> Path:
    """清理根目录。`PGOPS_CLEAN_ROOT` 可覆盖, 缺省 `Path.cwd()`。

    缺省取 cwd 而不是 `__file__` 的父目录: Executor 显式传了 `cwd=store.home()`,
    而脚本自身在 `backend/scripts/` 下 —— 用 `__file__` 推会把根算到 backend,
    于是 `.trae/logs`(在仓根)永远扫不到, 症状是"清理动作天天成功、磁盘天天满"。
    """
    raw = (os.environ.get(ENV_ROOT) or "").strip()
    return Path(raw).expanduser() if raw else Path.cwd()


def env_dirs() -> tuple[str, ...]:
    """运维自行扩的白名单目录(逗号分隔的相对路径)。为空即用 ALLOW_RELPATHS。"""
    raw = (os.environ.get(ENV_DIRS) or "").strip()
    if not raw:
        return ALLOW_RELPATHS
    return tuple(p.strip().replace("\\", "/").strip("/") for p in raw.split(",")
                 if p.strip())


def retention_days() -> tuple[float, str]:
    """保留期(天)。不可解析/越界 ⇒ 返回错误串(调用方 fail-closed 退出)。

    刻意**不**回落到默认值: 保留期是"删多久以前的东西"的唯一闸门, 配错了却静默
    按 14 天跑, 运维会以为自己的 90 天生效了 —— 那是一次不可逆的误删。
    """
    raw = (os.environ.get(ENV_RETENTION) or "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS, ""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        # 回显配置原值(截断): 这是运维自己填的旋钮, 不是敏感数据;
        # 只回类型名的话("str")对排查毫无信息量。
        return 0.0, f"retention_unparsable:{raw[:20]}"
    if not MIN_RETENTION_DAYS <= v <= MAX_RETENTION_DAYS:
        return 0.0, "retention_out_of_range"
    return v, ""


def forbidden_part(rel: Path) -> str:
    """相对路径里是否含禁用部件; 命中返回该部件名, 否则空串。"""
    for part in rel.parts:
        if part.lower() in FORBIDDEN_PARTS:
            return part
    return ""


def disk_usage(root: Path) -> tuple[int, int, float]:
    """(总字节, 空闲字节, 已用百分比)。查不到一律回 -1/0, 不猜。"""
    try:
        u = shutil.disk_usage(str(root))
    except OSError:
        return -1, -1, -1.0
    total = int(u.total)
    free = int(u.free)
    pct = round((total - free) / total * 100, 2) if total > 0 else -1.0
    return total, free, pct


# ------------------------------------------------------------------ 扫描
def scan(root: Path, dirs: tuple[str, ...], cutoff_ts: float) -> tuple[
        list[Path], dict[str, int], dict[str, int], dict[str, int]]:
    """扫出所有"可删且过期"的文件。

    返回 `(候选, 按目录计数, 跳过原因计数, 实际扫描量)`。第四项**只能由本函数给出**,
    不能让调用方拿 `len(dirs)` 与 `sum(skipped)` 去凑: 白名单目录整个不存在时, 前者
    把"试了 4 个"报成"扫了 4 个", 后者把 `dir_absent` 这类**目录级**跳过算成文件级
    扫描量 —— 于是台账上永远是一副"扫过了、没什么可删"的样子, 而真实症状是磁盘
    天天满(与 env_root 缺省取 cwd 的裁定同源: 报数必须反映真的动过手)。
    """
    cands: list[Path] = []
    by_dir: dict[str, int] = {}
    skipped: dict[str, int] = {}
    scanned = {"dirs_scanned": 0, "files_scanned": 0}

    def _skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    try:
        root_r = root.resolve()
    except OSError:
        _skip("root_unresolvable")
        return cands, by_dir, skipped, scanned

    for rel in dirs:
        if not rel:
            _skip("dir_empty")
            continue
        d = root / rel
        try:
            d_r = d.resolve()
        except OSError:
            _skip("dir_unresolvable")
            continue
        # 硬规则⑧: resolve 后必须仍在 root 之内(`..` 或绝对路径会跑到外面去)
        if d_r != root_r and root_r not in d_r.parents:
            _skip("dir_outside_root")
            continue
        bad = forbidden_part(Path(rel))
        if bad:
            _skip(f"dir_forbidden:{bad}")
            continue
        if not d_r.is_dir():
            _skip("dir_absent")
            continue
        scanned["dirs_scanned"] += 1     # 四道目录闸全过, 才是真的扫了这个目录
        n = 0
        for f in d_r.rglob("*"):
            try:
                if f.is_symlink():
                    # 不跟随软链: 一个指向数据目录的链接不该借清理动作落地
                    _skip("is_symlink")
                    continue
                if not f.is_file():
                    continue
                scanned["files_scanned"] += 1   # 只数常规文件: 目录与软链不算扫描量
                if not _NAME_RE.search(f.name):
                    _skip("name_not_loglike")
                    continue
                if f.stat().st_mtime >= cutoff_ts:
                    _skip("within_retention")
                    continue
                if f != f.resolve() and root_r not in f.resolve().parents:
                    _skip("file_outside_root")
                    continue
            except OSError:
                _skip("stat_failed")
                continue
            cands.append(f)
            n += 1
        if n:
            by_dir[rel] = n
    return cands, by_dir, skipped, scanned


# ------------------------------------------------------------------ 主流程
def _emit(payload: dict) -> None:
    """输出契约行: **必须是 stdout 最后一行**, 且键集恒为 PAYLOAD_KEYS(红线③)。"""
    full = {k: payload.get(k, 0 if k not in ("summary", "cutoff") else "")
            for k in PAYLOAD_KEYS}
    full["by_dir"] = dict(payload.get("by_dir") or {})
    full["skipped"] = dict(payload.get("skipped") or {})
    full["dry_run"] = bool(payload.get("dry_run"))
    full["root_exists"] = bool(payload.get("root_exists"))
    full["summary"] = str(payload.get("summary") or "none")[:MAX_SUMMARY]
    print(json.dumps(full, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pgops_disk_clean.py", add_help=False)
    ap.add_argument("--action", default="")
    ap.add_argument("--runbook-id", default="")
    ap.add_argument("--dry-run", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        # argparse 默认会 print 用法并 exit(2): 那会污染"最后一行是 JSON"的契约,
        # 故自己接管 —— 契约行的优先级高于人类可读的用法提示(用法进 stderr)。
        print("argv_unparsable", file=sys.stderr)
        _emit({"action": "none", "runbook_id": "none", "dry_run": False,
               "summary": "argv_unparsable"})
        return EXIT_USAGE

    base = {"action": ACTION_KEY, "runbook_id": args.runbook_id or "none",
            "dry_run": args.dry_run}
    if args.action != ACTION_KEY:
        base["summary"] = f"action_not_supported:{args.action or 'none'}"
        _emit(base)
        return EXIT_ACTION

    days, err = retention_days()
    if err:
        base.update({"summary": err, "retention_days": 0.0})
        _emit(base)
        return EXIT_CONFIG

    root = env_root()
    total, free, pct_before = disk_usage(root)
    base.update({"retention_days": days, "disk_total_bytes": total,
                 "disk_free_bytes": free, "disk_used_pct_before": pct_before})
    if not root.is_dir():
        # 只回显类名级别的信息, 不把绝对路径打进台账(硬规则⑩)
        base.update({"summary": "root_not_a_directory", "root_exists": False})
        _emit(base)
        return EXIT_ROOT
    base["root_exists"] = True

    now = datetime.now(UTC)
    cutoff_ts = now.timestamp() - days * 86400.0
    base["cutoff"] = datetime.fromtimestamp(cutoff_ts, UTC).isoformat(
        timespec="seconds")

    dirs = env_dirs()
    cands, by_dir, skipped, scanned = scan(root, dirs, cutoff_ts)
    base.update({"by_dir": by_dir, "skipped": skipped,
                 "matched": len(cands), **scanned})

    deleted = 0
    freed = 0
    errors = 0
    for f in cands:
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        if args.dry_run:
            deleted += 1          # 干跑口径: "将会删掉"的个数, 便于审批前看清代价
            freed += size
            continue
        try:
            f.unlink()
        except OSError:
            errors += 1           # 见 docstring: 单个删不动是环境状态, 不判失败
            continue
        deleted += 1
        freed += size

    base.update({"deleted": deleted, "errors": errors, "freed_bytes": freed})
    total_a, free_a, pct_after = disk_usage(root)
    base.update({"disk_total_bytes": total_a, "disk_free_bytes": free_a,
                 "disk_used_pct_after": pct_after})

    verb = "干跑命中" if args.dry_run else "已清理"
    base["summary"] = (f"{verb} {deleted} 个过期日志/临时文件, 释放 {freed} 字节, "
                       f"保留期 {days:.0f} 天, 磁盘占用 {pct_before}% → {pct_after}%")
    if errors:
        base["summary"] += f"; {errors} 个文件删不动(被占用), 已计入 errors"
    _emit(base)

    if not args.dry_run and len(cands) > 0 and deleted == 0:
        return EXIT_NOEFFECT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
