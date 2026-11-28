"""AutoDL 容器实例 Pro 算力池统一门面(设计文档 §5.5)

全项目唯一算力入口: 开关机 / 实例锁 / 文件传输 / 远端执行 / 余额止损
一律经本模块, 业务侧不得再直连 SSH 坐标或 AutoDL API。

四条设计约束(§5.5):
  1. 复用 adh_power 已实证逻辑(call / candidate_uuids), 不复制代码
     —— 微短剧产线零改动、零回归风险
  2. 凭证一律 env 注入(ADH_API_TOKEN / ADH_TOKEN_FILE / ADH_PASSWORD),
     代码内不得出现任何默认明文坐标
  3. 余额止损前置: acquire() 先查 balance(), 低于 ADH_MIN_BALANCE
     (默认 ¥20) 直接返回 None + 告警
  4. release() 默认关机(按量计费纪律: 跑完即关); 语音在线池例外 ——
     常驻期由 compute_scheduler 的 keep_warm 定时器控制(§5.7)

继承 §5.2 五条铁律:
  - Pro 每次开机 SSH 坐标都变, 一律实时 snapshot, 禁止缓存
  - AutoDL API 全端点仅认 query 参数; Content-Type: application/json
    只在 body 存在时声明 —— 两条坑已封装在 adh_power.call(), 本模块
    不重复实现
  - 开发者 API 实例面仅覆盖"容器实例 Pro"(语音池必须全用 Pro)
  - 长跑任务 print 必须 flush(管道下块缓冲曾致 30 分钟无输出)

双池隔离(§5.3): 首位候选刻意错开是第一道隔离, Redis 实例锁
zx:adh:lock:{uuid} 是第二道; 被锁视同无资源, 自动跳下一台。
"""

import base64
import functools
import hashlib
import io
import logging
import os
import sys
import tarfile
import time
import uuid as _uuid_mod
from dataclasses import dataclass, field
from pathlib import Path

# 长跑进度实时(铁律5)
print = functools.partial(print, flush=True)

log = logging.getLogger(__name__)

# adh_power 在 backend 根目录(运维脚本层), 本模块在 core/compute/ 下:
# 补 sys.path 后复用其已实证的 call()/candidate_uuids()(约束1)
_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
import adh_power

# 分块 base64 传输块大小(adh_put 已实证: 单条 exec_command 命令行长度上限)
CHUNK = 60000
# tar 打包排除目录(同 adh_put)
_SKIP_DIRS = ("__pycache__", ".git", "node_modules", "venv", ".pytest_cache")
# 实例锁键前缀(§5.3)
LOCK_PREFIX = "zx:adh:lock:"
# 锁释放: 比对 token 再删, 避免误删他人续期后的锁
_UNLOCK_LUA = ("if redis.call('get', KEYS[1]) == ARGV[1] "
               "then return redis.call('del', KEYS[1]) else return 0 end")

POOL_KEYS = {"speech": "ADH_SPEECH_PRO_UUIDS",
             "evo": "ADH_EVO_PRO_UUIDS",
             "dh": "ADH_PRO_UUIDS"}


@dataclass
class Lease:
    """一次算力租约(坐标实时 snapshot 所得, 禁止跨会话缓存)"""

    uuid: str
    host: str
    port: int
    user: str = "root"
    password: str = ""
    pool: str = "speech"
    # None = Redis 不可用降级放行(未真正持锁)
    lock_token: str | None = None
    acquired_at: float = field(default_factory=time.time)

    def age_s(self) -> float:
        return time.time() - self.acquired_at


@dataclass
class ExecResult:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


# ============================================================
#  候选序 / 锁 / 开机(模块级原语, 便于单测打桩)
# ============================================================

def _candidates(pool: str, preferred: str = "") -> list:
    """双池候选序(§5.3): preferred > pool 专属键(逗号有序, 首位刻意
    错开) > adh_power.candidate_uuids()(继承 ADH_PRO_UUIDS >
    ADH_INSTANCE_UUID 既有优先级); 去重保序。"""
    key = POOL_KEYS.get(pool, "ADH_PRO_UUIDS")
    out: list = []
    for u in [preferred.strip(),
              *[x.strip() for x in os.environ.get(key, "").split(",")],
              *adh_power.candidate_uuids()]:
        if u and u not in out:
            out.append(u)
    return out


def _redis():
    """同步 Redis 客户端(懒加载单例)。

    core/locks.py 是 redis.asyncio 双模式锁工厂, 本模块是同步链路
    (urllib + paramiko), 故独立实现。Redis 不可用时返回 None, 调用方
    降级放行(可用性优先: 算力不可达不能阻塞语音链路, §5.7)。
    """
    global _REDIS, _REDIS_TRIED
    if _REDIS_TRIED:
        return _REDIS
    _REDIS_TRIED = True
    url = (os.environ.get("ADH_REDIS_URL")
           or os.environ.get("REDIS_URL")
           or "redis://127.0.0.1:6379/0")
    try:
        import redis
        c = redis.Redis.from_url(url, socket_connect_timeout=3,
                                 socket_timeout=3, decode_responses=True)
        c.ping()
        _REDIS = c
    except Exception as e:  # noqa: BLE001
        log.warning("Redis 不可用(%s), 实例锁降级放行", str(e)[:120])
        print(f"[pool] ⚠ Redis 不可用({str(e)[:80]})——实例锁降级放行")
        _REDIS = None
    return _REDIS


_REDIS = None
_REDIS_TRIED = False


def _reset_redis() -> None:
    """测试/重连用: 清空懒加载单例"""
    global _REDIS, _REDIS_TRIED
    _REDIS, _REDIS_TRIED = None, False


def _try_lock(uuid: str, ttl: int) -> tuple[str | None, bool]:
    """抢实例锁 zx:adh:lock:{uuid}。

    返回 (token, busy):
      token 非空          → 抢到锁
      (None, False)       → Redis 不可用, 降级放行
      (None, True)        → 被他池占用, 调用方须换下一台
    """
    c = _redis()
    if c is None:
        return None, False
    token = _uuid_mod.uuid4().hex
    key = LOCK_PREFIX + uuid
    try:
        if c.set(key, token, nx=True, ex=max(30, ttl)):
            return token, False
        return None, True
    except Exception as e:  # noqa: BLE001
        log.warning("抢锁异常(%s), 降级放行", str(e)[:120])
        return None, False


def _unlock(uuid: str, token: str | None) -> bool:
    """释放锁(token 比对; token=None 表示降级期未真正持锁)"""
    if not token:
        return False
    c = _redis()
    if c is None:
        return False
    try:
        return bool(c.eval(_UNLOCK_LUA, 1, LOCK_PREFIX + uuid, token))
    except Exception as e:  # noqa: BLE001
        log.warning("释放锁失败(%s), 等 TTL 自然过期", str(e)[:120])
        return False


def extend_lock(uuid: str, token: str | None, ttl: int) -> bool:
    """keep_warm 续期(§5.7 常驻期用): 仅当仍持锁时刷新 TTL"""
    if not token:
        return False
    c = _redis()
    if c is None:
        return False
    lua = ("if redis.call('get', KEYS[1]) == ARGV[1] "
           "then return redis.call('expire', KEYS[1], ARGV[2]) "
           "else return 0 end")
    try:
        return bool(c.eval(lua, 1, LOCK_PREFIX + uuid, token, str(ttl)))
    except Exception as e:  # noqa: BLE001
        log.warning("续期失败(%s)", str(e)[:120])
        return False


def _snapshot(uuid: str) -> dict | None:
    """实时 SSH 坐标(铁律1: Pro 每次开机坐标都变, 绝不缓存)"""
    b = adh_power.call("GET", "/api/v1/dev/instance/pro/snapshot",
                       {"instance_uuid": uuid})
    d = b.get("data") or {}
    if b.get("code") == "Success" and d.get("proxy_host"):
        return {"host": d["proxy_host"],
                "port": int(d.get("ssh_port") or 0),
                "password": d.get("root_password", "")}
    return None


def _ensure_one(uuid: str, wait_s: int = 120) -> tuple[dict | None, str]:
    """单台开机闭环(§5.3.1): status → power_on → 5s 轮询 → snapshot。

    刻意不用 adh_power.ensure() —— 它自带候选序回退且不感知 Redis 锁,
    会造成"持 A 的锁、跑在 B 上"的锁机错配。API 调用仍全部复用
    adh_power.call()(约束1: 不复制 query 参数封装)。
    返回 (坐标 dict, 错误说明)。
    """
    st = adh_power.call("GET", "/api/v1/dev/instance/pro/status",
                        {"instance_uuid": uuid}).get("data") or ""
    booted = False
    if st != "running":
        b = adh_power.call("POST", "/api/v1/dev/instance/pro/power_on",
                           {"instance_uuid": uuid, "payload": "gpu"})
        if b.get("code") != "Success":
            # 无库存(InternalError)/欠费/形态不符 → 调用方换下一台
            return None, f"power_on {b.get('msg') or b.get('code')}"
        booted = True
        print(f"[pool] {uuid} {st or '?'} → power_on, 轮询 running ...")
        for _ in range(max(1, wait_s // 5)):
            time.sleep(5)
            st = adh_power.call("GET", "/api/v1/dev/instance/pro/status",
                                {"instance_uuid": uuid}).get("data") or ""
            if st == "running":
                break
        if st != "running":
            return None, f"开机超时({st or '?'})"
    d = _snapshot(uuid)
    if not d:
        if booted:
            # 刚开机却拿不到坐标 → 立即关回, 不让它空转烧钱
            adh_power.call("POST", "/api/v1/dev/instance/pro/power_off",
                           {"instance_uuid": uuid})
        return None, "snapshot 失败"
    print(f"[pool] {uuid} running @ {d['host']}:{d['port']}")
    return d, ""


def _pack_tar(local_dir, exts: tuple) -> tuple[bytes, int]:
    """目录打包 tar.gz(仅 exts 后缀, 排除 _SKIP_DIRS)——adh_put 范式"""
    buf = io.BytesIO()
    count = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for root, dirs, files in os.walk(local_dir):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            for f in files:
                if not f.endswith(exts):
                    continue
                p = os.path.join(root, f)
                arc = os.path.relpath(p, local_dir).replace("\\", "/")
                tf.add(p, arcname=arc)
                count += 1
    return buf.getvalue(), count


# ============================================================
#  门面
# ============================================================

class AutoDLPool:
    """AutoDL 容器实例 Pro 算力池统一门面。

    继承 dh_batch 六步范式的 0/3/5 步, 屏蔽 SSH 细节。
    所有坐标一律实时 snapshot, 禁止缓存。

    用法:
        pool = AutoDLPool("speech")
        lease = pool.acquire()
        if not lease:
            ...  # 三级降级链(§5.7), 不阻塞业务
        try:
            pool.put_dir(lease, "services", "/root/autodl-tmp/services")
            r = pool.exec(lease, "nvidia-smi")
        finally:
            pool.release(lease)          # 默认关机 + 释放锁
    """

    def __init__(self, pool: str = "speech"):
        if pool not in POOL_KEYS:
            raise ValueError(f"pool 须为 {sorted(POOL_KEYS)} 之一, 收到 {pool}")
        self.pool = pool

    # ---------- 配置(全部实时读 env, 便于测试 monkeypatch) ----------

    @property
    def candidates(self) -> list:
        return _candidates(self.pool)

    @property
    def wait_s(self) -> int:
        return int(os.environ.get("ADH_ACQUIRE_TIMEOUT_S", "120"))

    @property
    def min_balance(self) -> float:
        return float(os.environ.get("ADH_MIN_BALANCE", "20"))

    @property
    def lock_ttl(self) -> int:
        """锁 TTL = 预估时长 × ADH_LOCK_TTL_MULT(默认 2)"""
        est = int(os.environ.get("ADH_LOCK_EST_S", "1800"))
        mult = int(os.environ.get("ADH_LOCK_TTL_MULT", "2"))
        return max(60, est * mult)

    # ---------- 生命周期 ----------

    def acquire(self, wait_s: int = 0, preferred: str = "",
                use_lock: bool = True) -> Lease | None:
        """候选序逐台: 抢锁 → ensure → snapshot 实时坐标。

        余额低于止损线直接拒绝开机; 无库存(InternalError) **或被锁**
        自动回退下一台(4 台全量候选序, §5.3); 全军覆没返回 None
        → 调用方走 §5.7 三级降级链(语音链路不阻塞)。

        use_lock=False —— 调试轨薄壳(adh_run/adh_put/adh_upload)专用:
        不占 Redis 锁, 因为调试轨 release(shutdown=False) 不关机, 持锁会
        让机器白占满 TTL(默认 3600s)。与改造前 ssh_connect_auto→ensure()
        的无锁行为完全一致(零回归)。余额止损闸门(约束3)仍生效。
        产线(批处理轨/在线池)一律用默认 True。
        """
        wait_s = wait_s or self.wait_s
        # ① 余额止损前置(约束3)
        bal = self.balance()
        if bal is not None and bal < self.min_balance:
            log.error("AutoDL 余额 ¥%.2f 低于止损线 ¥%.2f, 拒绝开机",
                      bal, self.min_balance)
            print(f"[pool] ⚠ 余额 ¥{bal:.2f} < 止损线 ¥{self.min_balance:.2f}"
                  f" —— 拒绝开机, 请先充值")
            return None
        # ② 逐台: 抢锁 → 开机
        ttl = self.lock_ttl
        errs: list = []
        for u in _candidates(self.pool, preferred):
            # 调试轨不占锁也不让路(token=None → _unlock 天然 no-op)
            token, busy = _try_lock(u, ttl) if use_lock else (None, False)
            if busy:
                errs.append(f"{u}: 被锁(他池占用)")
                print(f"[pool] {u} 被锁 → 换下一台")
                continue
            d, err = _ensure_one(u, wait_s)
            if not d:
                _unlock(u, token)      # 开机失败必须还锁(对称性纪律)
                errs.append(f"{u}: {err}")
                print(f"[pool] {u} 失败({err[:80]}) → 换下一台")
                continue
            return Lease(uuid=u, host=d["host"], port=d["port"],
                         password=d["password"], pool=self.pool,
                         lock_token=token)
        if errs:
            log.error("算力池全军覆没: %s", "; ".join(errs)[:300])
            print("[pool] 全部候选失败:", "; ".join(errs)[:200])
        else:
            print("[pool] 无候选实例(配置 ADH_*_PRO_UUIDS, 见 .env.example)")
        return None

    def release(self, lease: Lease | None, shutdown: bool = True) -> None:
        """按量计费纪律: 跑完即关。shutdown=False 仅限同会话连续补批
        (或语音在线池常驻, 由 keep_warm 定时器接管, §5.7)。

        关机失败不阻塞流程, 但必须告警 —— 按量计费下等于持续烧钱。
        锁只在真关机时释放; shutdown=False 保留锁至 TTL 过期/续期。
        """
        if lease is None:
            return
        if shutdown:
            b = adh_power.call("POST", "/api/v1/dev/instance/pro/power_off",
                               {"instance_uuid": lease.uuid})
            if b.get("code") != "Success":
                msg = str(b.get("msg") or b.get("code"))[:120]
                log.error("%s power_off 失败: %s —— 仍在扣费", lease.uuid, msg)
                print(f"[pool] ⚠ {lease.uuid} power_off 失败({msg})"
                      f" —— 按量计费仍在扣费, 请手工关机")
            else:
                print(f"[pool] {lease.uuid} 已关机(在线 {lease.age_s():.0f}s)")
            _unlock(lease.uuid, lease.lock_token)
        elif lease.lock_token:
            print(f"[pool] {lease.uuid} 保持在线(shutdown=False, "
                  f"锁留至 TTL {self.lock_ttl}s 或 keep_warm 续期)")
        else:
            # 调试轨(use_lock=False): 既没持锁也不关机, 生命周期归操作员
            print(f"[pool] {lease.uuid} 保持在线(调试轨, 未持锁; "
                  f"关机由产线轨或手工执行)")

    # ---------- 余额 ----------

    def balance(self) -> float | None:
        """POST /api/v1/dev/wallet/balance, ¥ = assets/1000。
        Token 未配/查询失败返回 None(调用方跳过止损检查, 不阻塞)。

        统一走 adh_power.call() —— dh_batch 旧实现用 json body 调同一
        端点, 与"全端点仅认 query 参数"实证矛盾, 已收口(附录 C.8)。
        """
        try:
            b = adh_power.call("POST", "/api/v1/dev/wallet/balance", {})
        except SystemExit:
            # adh_power._token() 缺 Token 时 raise SystemExit
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("余额查询失败: %s", str(e)[:120])
            return None
        if b.get("code") != "Success":
            return None
        try:
            return int((b.get("data") or {}).get("assets") or 0) / 1000
        except (TypeError, ValueError):
            return None

    # ---------- SSH ----------

    def _connect(self, lease: Lease):
        # paramiko 懒加载: 它是运维侧本地依赖, 不在 requirements.txt,
        # Web 应用进程(只用 balance/acquire/release)不需要它
        import paramiko
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(lease.host, port=lease.port, username=lease.user,
                  password=lease.password, timeout=30,
                  look_for_keys=False, allow_agent=False)
        return c

    def _client(self, lease: Lease):
        """取 SSH 连接; 坐标失效(实例重启过)则重新 snapshot 同一台后
        重试一次 —— 只认 lease.uuid, 绝不换机(锁在这台上)。"""
        try:
            return self._connect(lease)
        except Exception as first:
            d = _snapshot(lease.uuid)
            if not d:
                raise
            print(f"[pool] {lease.uuid} 坐标已变, 刷新 "
                  f"{d['host']}:{d['port']} 重连")
            lease.host, lease.port = d["host"], d["port"]
            lease.password = d["password"]
            try:
                return self._connect(lease)
            except Exception:  # noqa: BLE001
                raise RuntimeError(
                    f"SSH 重连失败({lease.uuid}): {str(first)[:120]}") from None

    # ---------- 执行 ----------

    def exec(self, lease: Lease, cmd: str, timeout: int = 300) -> ExecResult:
        c = self._client(lease)
        try:
            _, so, se = c.exec_command(cmd, timeout=timeout)
            out = so.read().decode("utf-8", "replace")
            err = se.read().decode("utf-8", "replace")
            code = so.channel.recv_exit_status()
            return ExecResult(code=code, stdout=out, stderr=err)
        finally:
            c.close()

    def exec_module(self, lease: Lease, module_path: str, func: str,
                    kwargs: dict | None = None, timeout: int = 1800,
                    python: str = "") -> ExecResult:
        """importlib 独立加载远端服务模块并调用(dh_batch 第 3 步范式:
        GPU 机 import 巨网不可控, 一律 spec_from_file_location 分段)。

        func 支持 "函数名" / "类名.方法名"(类会自动实例化)。
        kwargs 经 json 传递, 故只接受可 JSON 序列化值(Path 请传 str)。
        结构化结果在 stdout 的 "RESULT <json>" 行。
        """
        target, _, member = func.partition(".")
        py = (python or os.environ.get("ADH_REMOTE_PYTHON")
              or "/root/miniconda3/envs/py312/bin/python")
        script = (
            "import importlib.util, inspect, json\n"
            f"spec = importlib.util.spec_from_file_location('_adh', {module_path!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            f"target = getattr(mod, {target!r})\n"
            "obj = target() if inspect.isclass(target) else target\n"
            f"fn = getattr(obj, {member!r}) if {member!r} else obj\n"
            f"r = fn(**json.loads({json_dumps(kwargs or {})!r}))\n"
            "print('RESULT', json.dumps(r, ensure_ascii=False, default=str))\n"
        )
        b64 = base64.b64encode(script.encode()).decode()
        remote_py = "/tmp/_adh_call.py"
        r = self.exec(lease, f"echo {b64} | base64 -d > {remote_py}", 60)
        if not r.ok:
            return r
        return self.exec(lease, f"{py} {remote_py}", timeout=timeout)

    # ---------- 传输(分块 base64 + md5 双端校验, adh_put 范式) ----------

    def _put_bytes(self, lease: Lease, payload: bytes,
                   remote_path: str) -> bool:
        """AutoDL SFTP 子系统 open 报 ENOENT(疑 chroot), 故一律走
        exec 通道分块 base64; 落盘后 md5 双端校验。"""
        b64 = base64.b64encode(payload).decode()
        tmp = "/tmp/_adh_put.b64"
        self.exec(lease, f"rm -f {tmp}", 60)
        for i in range(0, len(b64), CHUNK):
            r = self.exec(lease,
                          f"printf '%s' '{b64[i:i + CHUNK]}' >> {tmp}", 120)
            if not r.ok:
                print(f"[pool] PUT FAIL 分块 {i}: {r.stderr[:200]}")
                return False
        parent = remote_path.rsplit("/", 1)[0] or "/"
        r = self.exec(lease,
                      f"mkdir -p '{parent}' && "
                      f"base64 -d {tmp} > '{remote_path}' && "
                      f"md5sum '{remote_path}' | cut -d' ' -f1", 300)
        want = hashlib.md5(payload).hexdigest()
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        got = lines[-1].strip() if lines else ""
        if r.ok and got == want:
            return True
        print(f"[pool] PUT FAIL {remote_path}: md5 {got or '空'} != {want} "
              f"{r.stderr[:200]}")
        return False

    def put_file(self, lease: Lease, local_path, remote_path: str) -> bool:
        return self._put_bytes(lease, Path(local_path).read_bytes(),
                               remote_path)

    def put_dir(self, lease: Lease, local_dir, remote_parent: str,
                exts: tuple = (".py",)) -> bool:
        """目录整体上传(tar.gz → 远端解包 → 文件数校验)"""
        payload, count = _pack_tar(local_dir, exts)
        if not count:
            print(f"[pool] put_dir: {local_dir} 下无 {exts} 文件")
            return False
        print(f"[pool] packed {count} files, {len(payload)} bytes gz")
        tmp_tgz = "/tmp/_adh_put.tar.gz"
        if not self._put_bytes(lease, payload, tmp_tgz):
            return False
        names = " -o ".join(f"-name '*{e}'" for e in exts)
        r = self.exec(lease,
                      f"mkdir -p '{remote_parent}' && "
                      f"tar -xzf {tmp_tgz} -C '{remote_parent}' && "
                      f"find '{remote_parent}' -type f \\( {names} \\) | wc -l",
                      300)
        n = r.stdout.strip().splitlines()[-1].strip() if r.stdout.strip() else ""
        ok = r.ok and n.isdigit() and int(n) >= count * 0.9
        print(f"[pool] remote files: {n or '?'} (本地 {count}) →",
              "OK" if ok else "FAIL", r.stderr[:200] if not ok else "")
        return ok

    def get_file(self, lease: Lease, remote_path: str, local_path) -> bool:
        """远端文件下载(base64 回传 + md5 双端校验)"""
        r = self.exec(lease,
                      f"md5sum '{remote_path}' | cut -d' ' -f1; "
                      f"echo __B64__; base64 -w0 '{remote_path}'", 600)
        if not r.ok or "__B64__" not in r.stdout:
            print(f"[pool] GET FAIL {remote_path}: {r.stderr[:200]}")
            return False
        head, _, tail = r.stdout.partition("__B64__")
        want = head.strip().splitlines()[-1].strip() if head.strip() else ""
        try:
            payload = base64.b64decode("".join(tail.split()))
        except Exception as e:  # noqa: BLE001
            print(f"[pool] GET FAIL base64 解码: {e}")
            return False
        got = hashlib.md5(payload).hexdigest()
        if got != want:
            print(f"[pool] GET FAIL {remote_path}: md5 {got} != {want}")
            return False
        p = Path(local_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
        print(f"[pool] GET OK {remote_path} → {p} ({len(payload)} bytes)")
        return True


# 便捷导入: json 只在 exec_module 用, 局部导入避免顶层多余依赖
def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)
