#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""data 目录版本化工具 (P0-2, 方案 §九-2)

机制: 内容寻址清单(content manifest)——对 data/ 下每个文件计算 SHA-256,
      生成 data/MANIFEST.<ver>.json; 内容无变化不产生新版本(幂等)。
      数据侧探针(PSI/KL/域占比)与指标统一标签 data_version 以清单版本号为源。

用法:
  python scripts/data_manifest.py snapshot   # 生成/前进版本(内容变化时)
  python scripts/data_manifest.py verify     # 校验当前目录与最新清单一致性(漂移退出码1)
  python scripts/data_manifest.py verify --version 3

纪律: 只读扫描 data/, 清单文件本身排除; SHA-256 为唯一摘要算法(安全硬规则)。
"""
import hashlib
import json
import sys
import time
from pathlib import Path

def _safe_resolve(p: Path) -> Path:
    # WinFsp/rclone 挂载卷上 Path.resolve() 会抛 WinError 0, 回退 absolute()
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


DATA_DIR = _safe_resolve(Path(__file__).absolute()).parents[2] / "data"
MANIFEST_GLOB = "MANIFEST.*.json"


def _iter_files(root: Path):
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.startswith("MANIFEST."):
            yield p


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _latest(root: Path):
    mans = sorted(root.glob(MANIFEST_GLOB))
    return mans[-1] if mans else None


def snapshot() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    entries = []
    total = 0
    for p in _iter_files(DATA_DIR):
        rel = p.relative_to(DATA_DIR).as_posix()
        size = p.stat().st_size
        entries.append({"path": rel, "sha256": _sha256(p), "bytes": size})
        total += size

    prev = _latest(DATA_DIR)
    if prev is not None:
        old = json.loads(prev.read_text(encoding="utf-8"))
        if old.get("entries") == entries:
            print("NO_CHANGE version=%s files=%d" % (old["version"], len(entries)))
            return 0

    seq = 1
    if prev is not None:
        try:
            seq = int(prev.stem.split(".")[1]) + 1
        except (IndexError, ValueError):
            seq = 1
    version = "dv%03d" % seq
    man = {
        "version": version,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "algorithm": "sha256",
        "file_count": len(entries),
        "total_bytes": total,
        "entries": entries,
    }
    out = DATA_DIR / ("MANIFEST.%s.json" % version)
    out.write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    print("SNAPSHOT version=%s files=%d bytes=%d -> %s" % (version, len(entries), total, out.name))
    return 0


def verify(version: str | None = None) -> int:
    man_path = _latest(DATA_DIR)
    if version:
        man_path = DATA_DIR / ("MANIFEST.%s.json" % version)
    if man_path is None or not man_path.exists():
        print("VERIFY_FAIL no_manifest")
        return 1
    man = json.loads(man_path.read_text(encoding="utf-8"))
    expect = {e["path"]: e["sha256"] for e in man["entries"]}
    actual = {p.relative_to(DATA_DIR).as_posix(): _sha256(p) for p in _iter_files(DATA_DIR)}
    added = sorted(set(actual) - set(expect))
    removed = sorted(set(expect) - set(actual))
    changed = sorted(k for k in set(expect) & set(actual) if expect[k] != actual[k])
    ok = not (added or removed or changed)
    print("VERIFY version=%s files=%d %s" % (man["version"], len(expect), "OK" if ok else "DRIFT"))
    for k in added:
        print("  + %s" % k)
    for k in removed:
        print("  - %s" % k)
    for k in changed:
        print("  ~ %s" % k)
    return 0 if ok else 1


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "snapshot":
        return snapshot()
    if cmd == "verify":
        v = None
        if "--version" in argv:
            v = argv[argv.index("--version") + 1]
        return verify(v)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
