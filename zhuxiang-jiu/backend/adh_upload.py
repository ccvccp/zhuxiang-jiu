"""项目文件上传(exec+base64 通道, 规避 AutoDL SFTP 子系统限制)——CLI 薄壳
用法: python adh_upload.py [pool]      # pool ∈ speech|evo|dh(默认 dh)
通道实证: adh_run 的 exec_command 稳定可用; SFTP open 报 ENOENT
(疑 SFTP 子系统 chroot), 故走 base64 over exec。

传输实现已合并进 core.compute.AutoDLPool.put_file()(2026-10-25 §5.6,
md5 双端校验); 本文件只保留 INCLUDE_FILES 清单与 CLI 编排。
调试轨纪律: 不占 Redis 锁(use_lock=False)、不自动关机(shutdown=False)。
"""
import glob
import sys
from pathlib import Path

from core.compute.autodl_pool import AutoDLPool

SRC = Path(__file__).resolve().parent
DST = "/root/autodl-tmp"

INCLUDE_FILES = [
    "build_dh_dev.py",
    "build_sv73_dev.py",
    "adh_run.py",
    "services/sv73_digital_human_service.py",
    "services/sv73_script_service.py",
    "services/sv73_render_service.py",
    "services/sv73_pipeline_service.py",
    "services/llm_client.py",
    "services/joyvoice_service.py",
    "services/promo_service.py",
    "repositories/promo_repository.py",
    "core/helpers.py",
]


def _files() -> list:
    """清单存在性过滤 + services/sv73_*.py 通配补全, 去重排序"""
    out = []
    for name in INCLUDE_FILES:
        p = SRC / name
        if p.exists():
            out.append(p)
        else:
            print("  [skip 不存在]", name)
    for pat in ("services/sv73_*.py",):
        out.extend(Path(x) for x in glob.glob(str(SRC / pat)))
    return sorted(set(out))


def main() -> int:
    pool = sys.argv[1] if len(sys.argv) > 1 else "dh"
    files = _files()
    print(f"upload {len(files)} files -> {DST}")
    p = AutoDLPool(pool)
    lease = p.acquire(use_lock=False)
    if not lease:
        print("UPLOAD FAIL: 算力池无可用实例(候选序全失败, "
              "见 .env.example ADH_*_PRO_UUIDS / ADH_API_TOKEN)",
              file=sys.stderr)
        return 1
    ok = 0
    try:
        for f in files:
            rel = f.relative_to(SRC).as_posix()
            # 铁律: 远端路径一律纯字符串(Windows Path 会产反斜杠,
            # bash 里 mkdir/重定向全失败——实证)
            if p.put_file(lease, f, f"{DST}/{rel}"):
                ok += 1
                print("  ok:", rel)
            else:
                print("  MISMATCH:", rel)
    finally:
        p.release(lease, shutdown=False)
    print(f"upload done: {ok}/{len(files)}")
    return 0 if ok == len(files) else 1


if __name__ == "__main__":
    raise SystemExit(main())
