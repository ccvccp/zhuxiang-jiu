"""二进制/目录 tar 分块上传(base64 over exec 通道)——AutoDLPool CLI 薄壳
用法: python adh_put.py <本地目录> <远端父目录> [pool]
      pool ∈ speech|evo|dh(默认 dh, 即 ADH_PRO_UUIDS 候选序)

传输实现已合并进 core.compute.AutoDLPool.put_dir()(2026-10-25 §5.6):
tar.gz(仅 .py, 排除 __pycache__/.git/node_modules/venv/.pytest_cache)
→ base64 → 分块 printf >> 拼接 → base64 -d(md5 双端校验) → tar 解包
→ 远端文件数核对(≥ 本地 90%)。
连接坐标一律实时 snapshot(铁律1), 不再有 ADH_HOST/PORT 明文默认。
调试轨纪律: 不占 Redis 锁(use_lock=False)、不自动关机(shutdown=False)。
"""
import sys

from core.compute.autodl_pool import AutoDLPool


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    local_dir, remote_parent = sys.argv[1], sys.argv[2]
    pool = sys.argv[3] if len(sys.argv) > 3 else "dh"
    p = AutoDLPool(pool)
    lease = p.acquire(use_lock=False)
    if not lease:
        print("PUT FAIL: 算力池无可用实例(候选序全失败, "
              "见 .env.example ADH_*_PRO_UUIDS / ADH_API_TOKEN)",
              file=sys.stderr)
        return 1
    try:
        return 0 if p.put_dir(lease, local_dir, remote_parent) else 1
    finally:
        p.release(lease, shutdown=False)


if __name__ == "__main__":
    raise SystemExit(main())
