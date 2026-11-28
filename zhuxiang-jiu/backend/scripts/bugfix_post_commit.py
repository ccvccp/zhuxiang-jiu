"""post-commit 钩子: 隐性人工修正的唯一采集口(设计文档 §9.3 / §10.2 步骤 4)

钩子本体 `.git/hooks/post-commit` 只有十几行 sh, 全部逻辑放在这里, 理由有三:
    1. sh 里写不了 try/except, 而「任何异常都必须被吞掉」是本钩子的铁律;
    2. 逻辑落在 backend 内才能被 ruff 门禁与 pytest 覆盖, 裸 sh 脚本没人测;
    3. `.git/hooks/` 不受版本控制, 把可维护代码放那里等于放进了黑洞。

采集口径: 对比 `log_ai_generation` 留下的 AI 快照与**提交终稿**(`git show HEAD:path`,
不是工作区内容 —— 要学的是人真正提交的东西)。无快照的文件由 `capture_file_diff`
自行跳过并记 `no_ai_snapshot` 台账, 这是「宁可漏学不可错学」的设计行为, 不是故障。

卸载: 删掉 `.git/hooks/post-commit`, 或设环境变量 `BUGFIX_CAPTURE=off` 短路。
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services import bugfix_capture_service as capture
from services import bugfix_store_service as store

MAX_FILES = 20                # 单次提交最多处理文件数; 采集层必须快到让人忘记它存在
MAX_BYTES = 400_000           # 单文件超此字节数直接跳过, 防大文件把 commit 拖慢
GIT_TIMEOUT = 30              # 每个 git 子进程的超时秒数
LOG_MAX_BYTES = 256 * 1024
LOG_KEEP_LINES = 500
OFF_VALUES = frozenset({"off", "0", "false", "no"})
HOOK_NAME = "post-commit"
HOOK_MARKER = "# bugfix-agent-post-commit v1"
DEFAULT_BACKEND_REL = "zhuxiang-jiu/backend"   # 仓库根解析不出时的兜底布局


def _hook_body(rel_backend: str) -> str:
    """生成 sh 钩子正文; LF 换行 + 无 BOM 由 install_hook() 保证(sh 对 CRLF 极敏感)

    刻意做成函数而不是模块级 f-string 常量: 钩子里必须写死 backend 相对仓库根的
    路径, 而仓库根要靠 `git rev-parse` 才解析得出 —— 模块级求值会把 git 子进程
    拖进 import 路径, 任何 import 本模块的测试都会被真实 git 环境耦合。
    """
    rel = rel_backend or DEFAULT_BACKEND_REL
    return f"""#!/bin/sh
{HOOK_MARKER}
# 「代码BUG及代码错误修复Agent」隐性人工修正采集口(设计文档 §9.3)。
# 铁律: 绝不阻止提交、绝不向终端输出、任何异常一律吞掉。
# 与已启用的 pre-commit 职责正交(前者是提交前门禁, 本钩子是提交后信号采集),
# 不得合并、不得覆盖。短路: BUGFIX_CAPTURE=off; 卸载: 删除本文件。
if [ "$BUGFIX_CAPTURE" = "off" ]; then
  exit 0
fi
ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
BACKEND="$(cd "$ROOT" && cd "{rel}" 2>/dev/null && pwd)" || exit 0
[ -f "$BACKEND/scripts/bugfix_post_commit.py" ] || exit 0
cd "$BACKEND" 2>/dev/null || exit 0
if command -v python >/dev/null 2>&1; then
  PY=python
elif command -v py >/dev/null 2>&1; then
  PY="py -3"
else
  exit 0
fi
$PY scripts/bugfix_post_commit.py >/dev/null 2>&1 || true
exit 0
"""


def _log(text: str) -> None:
    """追加一行到 .trae/logs/bugfix-post-commit.log; 写日志本身失败也必须静默"""
    try:
        log_dir = store.home() / ".trae" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        f = log_dir / "bugfix-post-commit.log"
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with f.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {text}\n")
        if f.stat().st_size > LOG_MAX_BYTES:
            tail = f.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_KEEP_LINES:]
            f.write_text("\n".join(tail) + "\n", encoding="utf-8")
    except Exception as e:
        print(f"bugfix_post_commit log failed: {e}", file=sys.stderr)


def disabled() -> bool:
    """`BUGFIX_CAPTURE=off` 是钩子唯一短路开关(§10.2 步骤 4 的回退项)"""
    return (os.environ.get("BUGFIX_CAPTURE", "") or "").strip().lower() in OFF_VALUES


def _git(args: list[str], cwd: Path) -> tuple[int, bytes]:
    """跑 git 子进程: 参数列表形式, 禁用 shell=True(安全硬规则禁止项 3)"""
    try:
        p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                           timeout=GIT_TIMEOUT, check=False)
        return p.returncode, p.stdout or b""
    except Exception as e:
        _log(f"git {' '.join(args)} 失败(已吞): {e}")
        return 1, b""


@lru_cache(maxsize=1)
def repo_root() -> Path:
    code, out = _git(["rev-parse", "--show-toplevel"], BACKEND_DIR)
    if code == 0 and out.strip():
        return Path(out.decode("utf-8", "replace").strip())
    return BACKEND_DIR.parents[1]


def backend_prefix() -> str:
    """backend 相对仓库根的前缀(带尾斜杠); 不在仓库内则返回空串"""
    try:
        rel = BACKEND_DIR.relative_to(repo_root()).as_posix()
    except ValueError:
        return ""
    return "" if rel in ("", ".") else f"{rel}/"


def changed_files(rev: str = "HEAD", limit: int = MAX_FILES) -> list[str]:
    """本次提交改动的 backend 内 .py 文件, 返回 backend 相对 posix 路径

    路径口径必须与 `log_ai_generation` 入库时一致(backend 相对 + 正斜杠),
    否则 `latest_snapshot()` 查不到快照, 整次提交会被判 no_ai_snapshot 全跳过。
    """
    code, out = _git(["diff-tree", "--no-commit-id", "--name-only", "-r", rev], repo_root())
    if code != 0:
        return []
    prefix = backend_prefix()
    picked: list[str] = []
    for raw in out.decode("utf-8", "replace").splitlines():
        p = raw.strip()
        if not p.endswith(".py") or (prefix and not p.startswith(prefix)):
            continue
        rel = p[len(prefix):] if prefix else p
        if not rel or rel.startswith("..") or rel.startswith("."):
            continue
        picked.append(rel)
        if len(picked) >= limit:
            break
    return picked


def blob_text(rel_path: str, rev: str = "HEAD") -> str:
    """取提交终稿全文; 超限或取不到返回空串(调用方据此跳过)"""
    code, out = _git(["show", f"{rev}:{backend_prefix()}{rel_path}"], repo_root())
    if code != 0 or len(out) > MAX_BYTES:
        return ""
    return out.decode("utf-8", "replace")


def collect(rev: str = "HEAD", limit: int = MAX_FILES) -> dict[str, str]:
    files: dict[str, str] = {}
    for rel in changed_files(rev, limit):
        text = blob_text(rel, rev)
        if text:
            files[rel] = text
    return files


def run(rev: str = "HEAD", limit: int = MAX_FILES) -> dict:
    """钩子入口: 返回值只供日志与测试断言, 调用方永远拿到 exit 0"""
    if disabled():
        return {"success": True, "skipped": True, "reason": "BUGFIX_CAPTURE=off"}
    files = collect(rev, limit)
    if not files:
        return {"success": True, "files": 0, "captured": 0, "skipped": 0, "detail": []}
    res = capture.capture_commit(files, session_id=os.environ.get("BUGFIX_SESSION_ID", ""))
    _log(f"rev={rev} files={res.get('files')} captured={res.get('captured')} "
         f"skipped={res.get('skipped')}")
    return res


# ------------------------------------------------------------------ 安装 / 卸载
def hook_path() -> Path:
    return repo_root() / ".git" / "hooks" / HOOK_NAME


def hook_status() -> dict:
    """钩子现状; installed 只认本模块标记, 别人的同名钩子判 foreign 且绝不覆盖"""
    p = hook_path()
    if not p.exists():
        return {"exists": False, "installed": False, "foreign": False, "path": str(p), "size": 0}
    text = p.read_text(encoding="utf-8", errors="replace")
    mine = HOOK_MARKER in text
    return {"exists": True, "installed": mine, "foreign": bool(not mine),
            "path": str(p), "size": p.stat().st_size}


def install_hook(dry_run: bool = False) -> dict:
    """安装 post-commit(§10.2 步骤 4)

    三条不可让步的约束:
        1. 只写 `post-commit` 这一个文件名, 物理上碰不到已启用的 pre-commit;
        2. 已存在且不含本模块标记 ⇒ 判 foreign, 拒绝覆盖并原样返回;
        3. 落盘必须 LF + 无 BOM, 否则 Windows 上的 sh 会把 `\\r` 当命令的一部分。
    """
    p = hook_path()
    st = hook_status()
    if st["exists"] and st["foreign"]:
        return {"success": False, "reason": "exists_foreign", "path": str(p), "size": st["size"]}
    body = _hook_body(backend_prefix().rstrip("/")).replace("\r\n", "\n")
    if dry_run:
        return {"success": True, "dry_run": True, "path": str(p), "bytes": len(body.encode("utf-8"))}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body.encode("utf-8"))
    _log(f"install_hook ok path={p} bytes={len(body.encode('utf-8'))}")
    return {"success": True, "path": str(p), "bytes": p.stat().st_size, **hook_status()}


def uninstall_hook() -> dict:
    """卸载: 只删自己装的那份, foreign 钩子原样保留"""
    p = hook_path()
    st = hook_status()
    if not st["exists"]:
        return {"success": True, "reason": "not_installed"}
    if st["foreign"]:
        return {"success": False, "reason": "exists_foreign", "path": str(p)}
    p.unlink()
    _log(f"uninstall_hook ok path={p}")
    return {"success": True, "removed": str(p)}


def main() -> int:
    """永远返回 0: 提交已经发生, 钩子里报错既救不回什么, 又会让用户想删钩子(R12)"""
    try:
        run()
    except Exception as e:
        _log(f"未捕获异常(已吞): {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
