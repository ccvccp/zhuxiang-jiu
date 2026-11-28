"""AutoDLPool 单测(设计文档 §5.5 四约束 / §5.6 硬编码消除 / 附录 C.10)

全离线: 不依赖真实 GPU、AutoDL Token、生产机 SSH。
打桩策略——
  * adh_power.call          → FakeAPI(按 path 分派 + 全量调用录制)
  * adh_power.candidate_uuids → 空列表(候选序由 env 三键显式给定)
  * AutoDLPool._connect     → FakeSSH + FakeRemoteFS(本地模拟 exec 通道)
  * ap._redis               → FakeRedis(set nx/ex + 两段 Lua eval)
  * ap.time.sleep           → no-op(开机轮询不真等)

只有末尾两个真 Redis 往返用例挂 pytest.mark.redis, 无 Redis 时自动跳过。

运行: pytest test_autodl_pool.py
"""

import base64
import hashlib
import io
import os
import re
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import adh_power
from core.compute import autodl_pool as ap
from core.compute.autodl_pool import (AutoDLPool, ExecResult, Lease,
                                      LOCK_PREFIX, POOL_KEYS, _pack_tar)

# 三台候选(§5.3: 各池首位刻意错开 = 第一道隔离)
UUIDS = ("pro-a", "pro-b", "pro-c")
_TUNING_KEYS = ("ADH_MIN_BALANCE", "ADH_ACQUIRE_TIMEOUT_S", "ADH_LOCK_EST_S",
                "ADH_LOCK_TTL_MULT", "ADH_INSTANCE_UUID", "ADH_PRO_UUIDS",
                "ADH_SPEECH_PRO_UUIDS", "ADH_EVO_PRO_UUIDS",
                "ADH_REDIS_URL", "REDIS_URL", "ADH_REMOTE_PYTHON")


# ============================================================
#  替身
# ============================================================

class FakeAPI:
    """adh_power.call 替身: 按 path 分派, 记录全部调用供断言"""

    def __init__(self, balance=100.0, running=(), snapshots=None,
                 power_on_fail=(), never_running=(), power_off_fail=False):
        self.balance = balance                  # None = 查询失败
        self.running = set(running)             # 开机前就 running 的实例
        self.snapshots = snapshots or {}        # uuid → dict | None(失败)
        self.power_on_fail = set(power_on_fail)
        self.never_running = set(never_running)
        self.power_off_fail = power_off_fail
        self.calls = []
        self.powered_on = []
        self.powered_off = []

    # --- 断言辅助 ---
    def paths(self):
        return [p for _, p, _ in self.calls]

    def count(self, frag):
        return sum(1 for p in self.paths() if frag in p)

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, dict(body or {})))
        b = body or {}
        u = b.get("instance_uuid", "")
        if path.endswith("/wallet/balance"):
            if self.balance is None:
                return {"code": "InternalError", "msg": "boom"}
            return {"code": "Success",
                    "data": {"assets": int(round(self.balance * 1000))}}
        if path.endswith("/pro/status"):
            return {"code": "Success",
                    "data": "running" if u in self.running else "stopped"}
        if path.endswith("/pro/power_on"):
            if u in self.power_on_fail:
                return {"code": "InternalError", "msg": "无可用资源"}
            self.powered_on.append(u)
            if u not in self.never_running:
                self.running.add(u)     # 轮询首轮即 running(sleep 已打桩)
            return {"code": "Success"}
        if path.endswith("/pro/snapshot"):
            if u in self.snapshots:
                d = self.snapshots[u]
                if d is None:
                    return {"code": "InternalError", "msg": "snapshot 不可用"}
                return {"code": "Success", "data": d}
            return {"code": "Success",
                    "data": {"proxy_host": f"{u}.host",
                             "ssh_port": 30000 + len(u),
                             "root_password": f"pw-{u}"}}
        if path.endswith("/pro/power_off"):
            if self.power_off_fail:
                return {"code": "InternalError", "msg": "关机失败"}
            self.powered_off.append(u)
            self.running.discard(u)
            return {"code": "Success"}
        return {"code": "UnknownPath", "msg": path}


class FakeRedis:
    """同步 redis 替身: 只实现 set(nx,ex) / eval(解锁 + 续期两段 Lua)"""

    def __init__(self):
        self.store = {}
        self.ttls = {}
        self.eval_calls = []

    def ping(self):
        return True

    def set(self, key, val, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = val
        self.ttls[key] = ex
        return True

    def eval(self, script, numkeys, key, *args):
        self.eval_calls.append((key, args))
        if self.store.get(key) != args[0]:
            return 0                    # token 不匹配 → 不动别人的锁
        if "del" in script:
            self.store.pop(key, None)
            return 1
        if "expire" in script:
            self.ttls[key] = int(args[1])
            return 1
        return 0


class _Chan:
    def __init__(self, code):
        self._code = code

    def recv_exit_status(self):
        return self._code


class _Stream:
    def __init__(self, text, code=0):
        self._b = text.encode()
        self.channel = _Chan(code)

    def read(self):
        return self._b


class FakeRemoteFS:
    """exec 通道替身: 正则识别 adh_put 范式的几条远端命令"""

    def __init__(self):
        self.files = {}         # 远端路径 → bytes
        self.tmp = {}           # base64 分块暂存
        self.fail_md5 = False
        self.tar_count_override = None
        self.python_out = ""
        self.box = {}

    def handle(self, cmd):
        c = cmd.strip()
        m = re.fullmatch(r"rm -f (\S+)", c)
        if m:
            self.tmp.pop(m.group(1), None)
            return "", "", 0
        m = re.match(r"printf '%s' '([^']*)' >> (\S+)", c)
        if m:
            self.tmp[m.group(2)] = self.tmp.get(m.group(2), "") + m.group(1)
            return "", "", 0
        m = re.search(r"base64 -d (\S+) > '([^']+)' && md5sum", c)
        if m:
            payload = base64.b64decode(self.tmp.get(m.group(1), ""))
            self.files[m.group(2)] = payload
            digest = "0" * 32 if self.fail_md5 else hashlib.md5(payload).hexdigest()
            # 实现的命令尾部接了 `| cut -d' ' -f1`, 远端只回裸哈希
            return f"{digest}\n", "", 0
        m = re.search(r"tar -xzf (\S+) -C '([^']+)'", c)
        if m:
            tgz, dest = m.group(1), m.group(2)
            raw = self.files.get(tgz) or self.tmp.get(tgz, "")
            if isinstance(raw, str):
                raw = base64.b64decode(raw)
            names = []
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                for ti in tf.getmembers():
                    if ti.isfile():
                        names.append(ti.name)
                        self.files[f"{dest}/{ti.name}"] = tf.extractfile(ti).read()
            n = len(names) if self.tar_count_override is None else self.tar_count_override
            return f"{n}\n", "", 0
        m = re.match(r"md5sum '([^']+)' \| cut -d' ' -f1; echo __B64__; "
                     r"base64 -w0 '([^']+)'", c)
        if m:
            raw = self.files.get(m.group(1))
            if raw is None:
                return "", f"md5sum: {m.group(1)}: No such file", 1
            digest = "0" * 32 if self.fail_md5 else hashlib.md5(raw).hexdigest()
            b64 = base64.b64encode(raw).decode()
            # 同上: `| cut -d' ' -f1` 只留哈希, 路径不会回显
            return f"{digest}\n__B64__\n{b64}\n", "", 0
        m = re.match(r"echo (\S+) \| base64 -d > (\S+)", c)
        if m:
            self.files[m.group(2)] = base64.b64decode(m.group(1))
            return "", "", 0
        if c.endswith("/tmp/_adh_call.py"):
            return self.python_out, "", 0
        return "", "", 0


class FakeSSH:
    def __init__(self, fs):
        self.fs = fs
        self.cmds = []
        self.closed = False

    def set_missing_host_key_policy(self, *_):
        pass

    def exec_command(self, cmd, timeout=None):
        self.cmds.append(cmd)
        out, err, code = self.fs.handle(cmd)
        return None, _Stream(out, code), _Stream(err, code)

    def close(self):
        self.closed = True


# ============================================================
#  Fixtures
# ============================================================

@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """开机轮询不真等(§5.3.1 的 5s × N 轮)"""
    monkeypatch.setattr(ap.time, "sleep", lambda *_: None)


@pytest.fixture
def env3(monkeypatch):
    """三台候选 + 锁降级放行(默认不碰真 Redis); 清空调参键防 shell 泄漏"""
    for k in _TUNING_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ADH_PRO_UUIDS", ",".join(UUIDS))
    monkeypatch.setenv("ADH_SPEECH_PRO_UUIDS", "pro-b,pro-c,pro-a")
    monkeypatch.setenv("ADH_EVO_PRO_UUIDS", "pro-c,pro-a,pro-b")
    monkeypatch.setattr(adh_power, "candidate_uuids", lambda preferred="": [])
    monkeypatch.setattr(ap, "_redis", lambda: None)
    return monkeypatch


@pytest.fixture
def api(env3):
    """默认健康的 AutoDL API 替身"""
    a = FakeAPI()
    env3.setattr(adh_power, "call", a)
    return a


@pytest.fixture
def ssh(monkeypatch):
    """SSH exec 通道替身(传输/执行类用例)"""
    fs = FakeRemoteFS()

    def fake_connect(self, lease):
        c = FakeSSH(fs)
        fs.box.setdefault("clients", []).append(c)
        fs.box["last"] = c
        fs.box["lease"] = lease
        return c

    monkeypatch.setattr(AutoDLPool, "_connect", fake_connect)
    return fs


@pytest.fixture
def fake_redis(env3):
    r = FakeRedis()
    env3.setattr(ap, "_redis", lambda: r)
    return r


def _lease(uuid="pro-a", token=None, pool="dh"):
    return Lease(uuid=uuid, host=f"{uuid}.host", port=30005,
                 password=f"pw-{uuid}", pool=pool, lock_token=token)


def _all_cmds(fs) -> list:
    """exec() 每次调用独立建连并 close, 故完整命令轨迹须跨 client 聚合"""
    return [c for cli in fs.box.get("clients", []) for c in cli.cmds]


# ============================================================
#  A. 构造与配置(全实时读 env)
# ============================================================

def test_pool_rejects_unknown_key():
    for bad in ("bogus", "", "SPEECH", None):
        with pytest.raises(ValueError):
            AutoDLPool(bad)


def test_pool_accepts_three_tracks():
    assert [AutoDLPool(k).pool for k in ("speech", "evo", "dh")] == \
        ["speech", "evo", "dh"]


def test_pool_keys_cover_every_track():
    """每个池键都必须有独立 env 名(双池隔离的前提)"""
    assert set(POOL_KEYS) == {"speech", "evo", "dh"}
    assert len(set(POOL_KEYS.values())) == 3


def test_config_properties_read_env_live(env3):
    """配置实时读 env(不缓存), 便于运维改参与测试 monkeypatch"""
    p = AutoDLPool("dh")
    assert (p.wait_s, p.min_balance, p.lock_ttl) == (120, 20.0, 3600)
    env3.setenv("ADH_ACQUIRE_TIMEOUT_S", "45")
    env3.setenv("ADH_MIN_BALANCE", "3.5")
    env3.setenv("ADH_LOCK_EST_S", "600")
    env3.setenv("ADH_LOCK_TTL_MULT", "3")
    assert (p.wait_s, p.min_balance, p.lock_ttl) == (45, 3.5, 1800)


def test_lock_ttl_has_60s_floor(env3):
    """TTL 下限 60s: 防误配 0 导致锁瞬间失效、双池同时抢同一台"""
    env3.setenv("ADH_LOCK_EST_S", "1")
    env3.setenv("ADH_LOCK_TTL_MULT", "1")
    assert AutoDLPool("dh").lock_ttl == 60


def test_try_lock_uses_max_30s_even_if_ttl_smaller(fake_redis):
    ap._try_lock("pro-a", 5)
    assert fake_redis.ttls[LOCK_PREFIX + "pro-a"] == 30


# ============================================================
#  B. 候选序(§5.3: preferred > 池专属键 > adh_power 兜底, 去重保序)
# ============================================================

def test_candidates_preferred_wins_first_slot(env3):
    assert ap._candidates("dh", "pro-c")[0] == "pro-c"
    assert ap._candidates("dh", " pro-c ")[0] == "pro-c"      # 容忍空格


def test_candidates_follow_pool_key_order(env3):
    assert ap._candidates("dh") == list(UUIDS)
    assert ap._candidates("speech") == ["pro-b", "pro-c", "pro-a"]
    assert ap._candidates("evo") == ["pro-c", "pro-a", "pro-b"]


def test_first_candidates_are_staggered(env3):
    """第一道隔离: 三池首位互不相同, 天然分流"""
    firsts = [ap._candidates(k)[0] for k in ("speech", "evo", "dh")]
    assert len(set(firsts)) == 3


def test_candidates_dedup_preserve_order(env3):
    """preferred 与池键重复时不产生第二份(否则同一台会被开两次机)"""
    got = ap._candidates("dh", "pro-b")
    assert got == ["pro-b", "pro-a", "pro-c"]
    assert len(got) == len(set(got))


def test_candidates_append_adh_power_fallback(env3):
    """池键之外的实例作末位兜底(继承 ADH_PRO_UUIDS > ADH_INSTANCE_UUID)"""
    env3.setattr(adh_power, "candidate_uuids",
                 lambda preferred="": ["pro-b", "pro-z"])
    assert ap._candidates("dh") == ["pro-a", "pro-b", "pro-c", "pro-z"]


def test_candidates_drops_empty_entries(env3):
    env3.setenv("ADH_PRO_UUIDS", "pro-a,, ,pro-b,")
    assert ap._candidates("dh") == ["pro-a", "pro-b"]
    assert ap._candidates("dh", "  ") == ["pro-a", "pro-b"]


def test_candidates_unknown_pool_falls_back_to_dh_key(env3):
    assert ap._candidates("nope") == ap._candidates("dh")


def test_pool_candidates_property(env3):
    assert AutoDLPool("speech").candidates == ["pro-b", "pro-c", "pro-a"]


# ============================================================
#  C. 余额止损前置(约束3)
# ============================================================

def test_balance_converts_assets_to_yuan(env3):
    env3.setattr(adh_power, "call", FakeAPI(balance=12.345))
    assert AutoDLPool("dh").balance() == 12.345


def test_balance_none_when_query_fails(env3):
    env3.setattr(adh_power, "call", FakeAPI(balance=None))
    assert AutoDLPool("dh").balance() is None


def test_balance_swallows_systemexit(env3):
    """adh_power._token() 缺 Token 时 raise SystemExit —— 不能让它掀翻调用方"""
    def boom(*a, **k):
        raise SystemExit("缺 ADH_API_TOKEN")
    env3.setattr(adh_power, "call", boom)
    assert AutoDLPool("dh").balance() is None


def test_balance_swallows_generic_exception(env3):
    def boom(*a, **k):
        raise OSError("network down")
    env3.setattr(adh_power, "call", boom)
    assert AutoDLPool("dh").balance() is None


def test_balance_uses_query_style_call_not_json_body(env3):
    """铁律2/3: 全端点仅认 query 参数 —— 收口后只允许经 adh_power.call"""
    a = FakeAPI(balance=50.0)
    env3.setattr(adh_power, "call", a)
    AutoDLPool("dh").balance()
    assert a.calls == [("POST", "/api/v1/dev/wallet/balance", {})]


def test_acquire_refuses_when_balance_below_floor(env3):
    a = FakeAPI(balance=5.0)
    env3.setattr(adh_power, "call", a)
    assert AutoDLPool("dh").acquire() is None
    assert a.powered_on == []           # 一分钱没花: 闸门在开机之前
    assert a.count("/pro/power_on") == 0


def test_acquire_respects_custom_floor(env3):
    env3.setenv("ADH_MIN_BALANCE", "50")
    a = FakeAPI(balance=30.0)
    env3.setattr(adh_power, "call", a)
    assert AutoDLPool("dh").acquire() is None
    assert a.powered_on == []


def test_acquire_proceeds_when_balance_at_floor(env3):
    """等于止损线放行(判据是严格小于)"""
    env3.setattr(adh_power, "call", FakeAPI(balance=20.0))
    assert AutoDLPool("dh").acquire() is not None


def test_balance_none_skips_gate_and_still_acquires(env3):
    """Token 未配 → 跳过止损检查(可用性优先, 不阻塞语音链路)"""
    env3.setattr(adh_power, "call", FakeAPI(balance=None))
    lease = AutoDLPool("dh").acquire()
    assert lease is not None and lease.uuid == "pro-a"


# ============================================================
#  D. acquire 回退链 + 锁对称性
# ============================================================

def test_acquire_returns_snapshot_coordinates(api):
    """铁律1: 坐标一律实时 snapshot, 不得来自缓存或源码常量"""
    lease = AutoDLPool("dh").acquire()
    assert (lease.uuid, lease.host, lease.password) == ("pro-a", "pro-a.host", "pw-pro-a")
    assert lease.pool == "dh" and lease.user == "root"
    assert lease.age_s() >= 0


def test_acquire_skips_running_instance_without_power_on(api):
    """已 running → 不重复 power_on(省一次 API + 不打断在跑的任务)"""
    api.running.add("pro-a")
    AutoDLPool("dh").acquire()
    assert api.powered_on == []
    assert api.count("/pro/status") == 1


def test_acquire_falls_through_when_no_stock(api):
    """无库存(InternalError) → 自动换下一台(§5.3 四台全量候选序)"""
    api.power_on_fail.add("pro-a")
    lease = AutoDLPool("dh").acquire()
    assert lease.uuid == "pro-b"
    assert api.powered_on == ["pro-b"]


def test_acquire_falls_through_two_failures(api):
    api.power_on_fail.update({"pro-a", "pro-b"})
    assert AutoDLPool("dh").acquire().uuid == "pro-c"


def test_acquire_returns_none_when_all_exhausted(api):
    api.power_on_fail.update(UUIDS)
    assert AutoDLPool("dh").acquire() is None
    assert api.powered_on == []


def test_acquire_returns_none_when_no_candidates(env3):
    env3.setenv("ADH_PRO_UUIDS", "")
    assert AutoDLPool("dh").acquire() is None


def test_acquire_skips_locked_instance(fake_redis, api):
    """被锁视同无资源(第二道隔离): 他池占用 → 直接跳下一台"""
    fake_redis.store[LOCK_PREFIX + "pro-a"] = "other-pool-token"
    lease = AutoDLPool("dh").acquire()
    assert lease.uuid == "pro-b"
    assert api.powered_on == ["pro-b"]                      # 没碰被锁那台
    assert fake_redis.store[LOCK_PREFIX + "pro-a"] == "other-pool-token"


def test_acquire_holds_lock_on_success(fake_redis, api):
    lease = AutoDLPool("dh").acquire()
    assert lease.lock_token
    key = LOCK_PREFIX + "pro-a"
    assert fake_redis.store[key] == lease.lock_token
    assert fake_redis.ttls[key] == 3600                     # 1800 × 2


def test_acquire_unlocks_when_boot_fails(fake_redis, api):
    """对称性纪律: 开机失败必须还锁, 否则该台被幽灵锁占满 TTL"""
    api.power_on_fail.add("pro-a")
    AutoDLPool("dh").acquire()
    assert LOCK_PREFIX + "pro-a" not in fake_redis.store
    assert fake_redis.store[LOCK_PREFIX + "pro-b"]          # 成功那台仍持锁


def test_acquire_unlocks_when_all_boot_fail(fake_redis, api):
    api.power_on_fail.update(UUIDS)
    assert AutoDLPool("dh").acquire() is None
    assert fake_redis.store == {}


def test_acquire_reports_boot_timeout(api):
    """power_on 成功但迟迟不 running → 超时换下一台(不无限等)"""
    api.never_running.add("pro-a")
    lease = AutoDLPool("dh").acquire(wait_s=10)
    assert lease.uuid == "pro-b"
    assert api.count("/pro/status") >= 3                    # 确实轮询过


def test_acquire_preferred_is_tried_first(api):
    lease = AutoDLPool("dh").acquire(preferred="pro-c")
    assert lease.uuid == "pro-c"


def test_acquire_wait_s_defaults_to_env(api, env3):
    env3.setenv("ADH_ACQUIRE_TIMEOUT_S", "15")
    api.never_running.update(UUIDS)
    assert AutoDLPool("dh").acquire() is None
    # wait_s=15 → range(max(1, 3)) = 3 轮 status 轮询/台 × 3 台
    assert api.count("/pro/status") == 3 * (1 + 3)


# ============================================================
#  E. use_lock=False —— 调试轨薄壳(§5.6, 零回归)
# ============================================================

def test_debug_track_never_touches_lock(fake_redis, api):
    """adh_run/adh_put/adh_upload 走此路: 不占锁也不因锁让路,
    与改造前 ssh_connect_auto→ensure() 的无锁行为完全一致"""
    fake_redis.store[LOCK_PREFIX + "pro-a"] = "other-pool-token"
    lease = AutoDLPool("dh").acquire(use_lock=False)
    assert lease.uuid == "pro-a"                # 被锁也照用(调试轨不让路)
    assert lease.lock_token is None
    assert fake_redis.eval_calls == []          # 从没试图解锁
    assert fake_redis.store[LOCK_PREFIX + "pro-a"] == "other-pool-token"


def test_debug_track_still_enforces_balance_gate(env3):
    """余额止损与锁策略无关, 调试轨同样生效(约束3)"""
    env3.setattr(adh_power, "call", FakeAPI(balance=1.0))
    assert AutoDLPool("dh").acquire(use_lock=False) is None


def test_debug_track_release_is_third_branch(fake_redis, api):
    """未持锁 + 不关机 → 只提示, 零 Redis 交互、零 power_off"""
    lease = AutoDLPool("dh").acquire(use_lock=False)
    AutoDLPool("dh").release(lease, shutdown=False)
    assert api.powered_off == []
    assert fake_redis.eval_calls == []


# ============================================================
#  F. snapshot 失败回滚(不让刚开的机空转烧钱)
# ============================================================

def test_snapshot_failure_rolls_back_power_off(api):
    api.snapshots["pro-a"] = None
    lease = AutoDLPool("dh").acquire()
    assert lease.uuid == "pro-b"
    assert api.powered_off == ["pro-a"]         # 自己开的机自己关回去


def test_empty_proxy_host_counts_as_snapshot_failure(api):
    api.snapshots["pro-a"] = {"proxy_host": "", "ssh_port": 0}
    AutoDLPool("dh").acquire()
    assert api.powered_off == ["pro-a"]


def test_snapshot_failure_on_running_instance_does_not_power_off(api):
    """不是我们开的机 → 无权关(可能是别人正在跑的在线池)"""
    api.running.add("pro-a")
    api.snapshots["pro-a"] = None
    lease = AutoDLPool("dh").acquire()
    assert lease.uuid == "pro-b"
    assert api.powered_off == []


# ============================================================
#  G. release 三分支(约束4: 默认关机)
# ============================================================

def test_release_default_powers_off_and_unlocks(fake_redis, api):
    lease = AutoDLPool("dh").acquire()
    token = lease.lock_token
    AutoDLPool("dh").release(lease)
    assert api.powered_off == ["pro-a"]
    assert fake_redis.store == {}                       # 锁已还
    assert fake_redis.eval_calls[0][1] == (token,)      # 且是按 token 比对还的


def test_release_shutdown_failure_still_unlocks(fake_redis, api):
    """关机失败不阻塞流程, 但必须还锁 + 告警(按量计费下等于持续烧钱)"""
    lease = AutoDLPool("dh").acquire()
    api.power_off_fail = True
    AutoDLPool("dh").release(lease)
    assert fake_redis.store == {}
    assert api.count("/pro/power_off") == 1             # 不重试轰炸


def test_release_keep_online_with_lock_keeps_lock(fake_redis, api):
    """在线池常驻: shutdown=False 且持锁 → 锁留至 TTL/keep_warm 续期"""
    lease = AutoDLPool("dh").acquire()
    AutoDLPool("dh").release(lease, shutdown=False)
    assert api.powered_off == []
    assert fake_redis.store[LOCK_PREFIX + "pro-a"] == lease.lock_token
    assert fake_redis.eval_calls == []


def test_release_none_is_noop(api):
    AutoDLPool("dh").release(None)
    AutoDLPool("dh").release(None, shutdown=False)
    assert api.calls == []


def test_release_unlock_ignores_foreign_token(fake_redis):
    """token 不匹配(锁已被他人续期/重抢) → 绝不误删"""
    fake_redis.store[LOCK_PREFIX + "pro-a"] = "someone-else"
    assert ap._unlock("pro-a", "my-stale-token") is False
    assert fake_redis.store[LOCK_PREFIX + "pro-a"] == "someone-else"


def test_unlock_without_token_is_noop(fake_redis):
    assert ap._unlock("pro-a", None) is False
    assert fake_redis.eval_calls == []


def test_extend_lock_refreshes_ttl_only_when_held(fake_redis):
    tok, _ = ap._try_lock("pro-a", 600)
    assert ap.extend_lock("pro-a", tok, 900) is True
    assert fake_redis.ttls[LOCK_PREFIX + "pro-a"] == 900
    assert ap.extend_lock("pro-a", "wrong", 900) is False
    assert ap.extend_lock("pro-a", None, 900) is False


def test_try_lock_busy_signal(fake_redis):
    tok, busy = ap._try_lock("pro-a", 600)
    assert tok and busy is False
    tok2, busy2 = ap._try_lock("pro-a", 600)
    assert tok2 is None and busy2 is True       # (None, True) = 换下一台


def test_redis_unavailable_degrades_to_pass_through(env3):
    """Redis 挂了不能阻塞算力(可用性优先): token=None + busy=False"""
    env3.setattr(ap, "_redis", lambda: None)
    assert ap._try_lock("pro-a", 600) == (None, False)
    assert ap._unlock("pro-a", "tok") is False
    assert ap.extend_lock("pro-a", "tok", 600) is False


# ============================================================
#  H. 传输(分块 base64 + md5 双端校验, adh_put 范式)
# ============================================================

def test_pack_tar_filters_exts_and_skips_dirs(tmp_path):
    (tmp_path / "a.py").write_text("a", encoding="utf-8")
    (tmp_path / "b.py").write_text("b", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "c.py").write_text("c", encoding="utf-8")
    for skip in ap._SKIP_DIRS:
        d = tmp_path / skip
        d.mkdir()
        (d / "leak.py").write_text("no", encoding="utf-8")

    payload, count = _pack_tar(tmp_path, (".py",))
    assert count == 3
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
        names = sorted(m.name for m in tf.getmembers())
    assert names == ["a.py", "b.py", "sub/c.py"]


def test_pack_tar_arcname_uses_forward_slash(tmp_path):
    """铁律: 远端路径一律正斜杠(Windows relpath 会产反斜杠, bash 全失败)"""
    deep = tmp_path / "x" / "y"
    deep.mkdir(parents=True)
    (deep / "z.py").write_text("z", encoding="utf-8")
    _, count = _pack_tar(tmp_path, (".py",))
    assert count == 1
    payload, _ = _pack_tar(tmp_path, (".py",))
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
        assert "\\" not in tf.getmembers()[0].name


def test_skip_dirs_matches_legacy_adh_put():
    """零回归: 排除集与改造前 adh_put.py 逐项相同"""
    assert ap._SKIP_DIRS == ("__pycache__", ".git", "node_modules", "venv",
                             ".pytest_cache")


def test_put_file_md5_double_check(ssh, api):
    src = b"print('hello')\n" * 100
    assert AutoDLPool("dh")._put_bytes(_lease(), src, "/root/autodl-tmp/x.py")
    assert ssh.files["/root/autodl-tmp/x.py"] == src


def test_put_file_chunked_over_60k(ssh, api):
    """超 CHUNK 走分块拼接(单条 exec_command 命令行长度上限)"""
    src = os.urandom(ap.CHUNK)          # base64 后 ≈ 4/3 × CHUNK > CHUNK
    assert AutoDLPool("dh")._put_bytes(_lease(), src, "/root/big.bin")
    assert ssh.files["/root/big.bin"] == src
    printf_cmds = [c for c in _all_cmds(ssh) if c.startswith("printf")]
    assert len(printf_cmds) > 1


def test_put_file_detects_md5_mismatch(ssh, api):
    ssh.fail_md5 = True
    assert AutoDLPool("dh")._put_bytes(_lease(), b"data", "/root/x.py") is False


def test_put_file_aborts_on_chunk_failure(ssh, api, monkeypatch):
    """分块写入失败立即中止, 不做半截文件"""
    monkeypatch.setattr(FakeRemoteFS, "handle",
                        lambda self, cmd: ("", "disk full", 1)
                        if cmd.startswith("printf") else ("", "", 0))
    assert AutoDLPool("dh")._put_bytes(_lease(), b"x" * 10, "/root/x.py") is False


def test_put_file_creates_parent_dir(ssh, api):
    AutoDLPool("dh")._put_bytes(_lease(), b"x", "/root/a/b/c.py")
    assert any("mkdir -p '/root/a/b'" in c for c in ssh.box["last"].cmds)


def test_put_file_accepts_path_object(ssh, api, tmp_path):
    """adh_upload 传 Path —— put_file 必须接受"""
    f = tmp_path / "svc.py"
    f.write_bytes(b"payload")
    assert AutoDLPool("dh").put_file(_lease(), f, "/root/svc.py")
    assert ssh.files["/root/svc.py"] == b"payload"


def test_put_dir_roundtrip(ssh, api, tmp_path):
    (tmp_path / "m.py").write_text("m", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "n.py").write_text("n", encoding="utf-8")
    ok = AutoDLPool("dh").put_dir(_lease(), tmp_path, "/root/autodl-tmp/svc")
    assert ok
    assert ssh.files["/root/autodl-tmp/svc/m.py"] == b"m"
    assert ssh.files["/root/autodl-tmp/svc/sub/n.py"] == b"n"


def test_put_dir_fails_when_nothing_to_pack(ssh, api, tmp_path):
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    assert AutoDLPool("dh").put_dir(_lease(), tmp_path, "/root/dst") is False


def test_put_dir_enforces_remote_count_threshold(ssh, api, tmp_path):
    """远端文件数 < 本地 90% → 判失败(解包残缺不能当成功)"""
    for i in range(10):
        (tmp_path / f"f{i}.py").write_text("x", encoding="utf-8")
    ssh.tar_count_override = 8
    assert AutoDLPool("dh").put_dir(_lease(), tmp_path, "/root/dst") is False
    ssh.tar_count_override = 9
    assert AutoDLPool("dh").put_dir(_lease(), tmp_path, "/root/dst") is True


def test_get_file_md5_double_check(ssh, api, tmp_path):
    ssh.files["/root/out.wav"] = b"RIFFxxxx"
    dst = tmp_path / "nested" / "out.wav"
    assert AutoDLPool("dh").get_file(_lease(), "/root/out.wav", dst)
    assert dst.read_bytes() == b"RIFFxxxx"          # 父目录自动创建


def test_get_file_detects_md5_mismatch(ssh, api, tmp_path):
    ssh.files["/root/out.wav"] = b"RIFFxxxx"
    ssh.fail_md5 = True
    assert AutoDLPool("dh").get_file(_lease(), "/root/out.wav",
                                     tmp_path / "o.wav") is False


def test_get_file_missing_remote(ssh, api, tmp_path):
    assert AutoDLPool("dh").get_file(_lease(), "/root/nope.wav",
                                     tmp_path / "o.wav") is False


# ============================================================
#  I. 执行 / 坐标失效重连
# ============================================================

def test_exec_result_ok_property():
    assert ExecResult(0, "out", "").ok is True
    assert ExecResult(1, "", "err").ok is False


def test_exec_returns_stdout_stderr_code(ssh, api):
    ssh.python_out = "ignored"
    r = AutoDLPool("dh").exec(_lease(), "echo hi")
    assert isinstance(r, ExecResult)
    assert ssh.box["last"].closed is True           # finally 必关连接


def test_client_refreshes_coordinates_but_never_switches_uuid(env3, monkeypatch):
    """坐标失效(实例重启过) → 重新 snapshot **同一台** 后重试一次。
    绝不换机: 锁在这台上, 换机 = 锁机错配。"""
    env3.setattr(adh_power, "call", FakeAPI())
    seen = []

    def fake_connect(self, lease):
        seen.append((lease.uuid, lease.host, lease.port))
        if len(seen) == 1:
            raise OSError("Connection refused")
        return FakeSSH(FakeRemoteFS())

    monkeypatch.setattr(AutoDLPool, "_connect", fake_connect)
    stale = Lease(uuid="pro-a", host="stale.host", port=11111, password="old")
    assert AutoDLPool("dh")._client(stale) is not None
    assert len(seen) == 2
    assert seen[1][0] == "pro-a"                    # 同一台
    assert (stale.host, stale.port) == ("pro-a.host", 30005)
    assert stale.password == "pw-pro-a"             # 密码也刷新了


def test_client_raises_original_when_snapshot_also_fails(env3, monkeypatch):
    a = FakeAPI(snapshots={"pro-a": None})
    env3.setattr(adh_power, "call", a)

    def fake_connect(self, lease):
        raise OSError("Connection refused")

    monkeypatch.setattr(AutoDLPool, "_connect", fake_connect)
    with pytest.raises(OSError):
        AutoDLPool("dh")._client(_lease("pro-a"))


def test_exec_module_uploads_importlib_loader(ssh, api):
    """GPU 机 import 巨网不可控 → 一律 spec_from_file_location 分段(铁律)"""
    ssh.python_out = 'RESULT {"ok": true}\n'
    r = AutoDLPool("dh").exec_module(_lease(), "/root/svc.py", "Svc.run",
                                     {"sid": 7})
    assert r.ok and "RESULT" in r.stdout
    script = ssh.files["/tmp/_adh_call.py"].decode()
    assert "spec_from_file_location" in script
    assert "'/root/svc.py'" in script and "'Svc'" in script and "'run'" in script
    assert '"sid": 7' in script
    assert "print('RESULT'" in script


def test_exec_module_honours_remote_python_env(env3, ssh, api):
    env3.setenv("ADH_REMOTE_PYTHON", "/opt/conda/bin/python3.11")
    AutoDLPool("dh").exec_module(_lease(), "/root/s.py", "f")
    assert any(c.startswith("/opt/conda/bin/python3.11 ")
               for c in ssh.box["last"].cmds)


def test_exec_module_stops_when_upload_fails(ssh, api, monkeypatch):
    monkeypatch.setattr(FakeRemoteFS, "handle",
                        lambda self, cmd: ("", "no space", 1))
    r = AutoDLPool("dh").exec_module(_lease(), "/root/s.py", "f")
    assert r.ok is False
    assert not any("_adh_call.py" in c and not c.startswith("echo")
                   for c in ssh.box["last"].cmds)


# ============================================================
#  J. §5.6 硬编码消除的回归断言(附录 C.10)
# ============================================================

_BACKEND = Path(__file__).resolve().parent
_FORBIDDEN = ("connect.westd.seetacloud.com", "31568",
              "47.236.61.117", "zhuxiang-backend-1")
_CLEANED = ("adh_run.py", "adh_put.py", "adh_upload.py", "dh_batch.py",
            "core/config.py", "core/compute/autodl_pool.py")


@pytest.mark.parametrize("name", _CLEANED)
def test_no_plaintext_coordinates_in_source(name):
    """约束2: 代码内不得出现任何默认明文坐标(六条硬编码已迁 env)"""
    src = (_BACKEND / name).read_text(encoding="utf-8")
    hits = [h for h in _FORBIDDEN if h in src]
    assert not hits, f"{name} 仍含明文坐标 {hits}"


def test_config_is_single_source_of_truth():
    """运维坐标单一事实源在 core.config, 消费方只 import 不各自定义"""
    from core import config
    for attr in ("ADH_SSH_HOST", "ADH_SSH_PORT", "ADH_SSH_USER",
                 "ADH_SSH_PASSWORD", "ZX_PROD_SSH_HOST", "ZX_PROD_CONTAINER",
                 "SV73_API"):
        assert hasattr(config, attr), f"core.config 缺 {attr}"
    assert callable(config.adh_ssh_ready)


def test_dh_batch_consumes_config_not_literals():
    """SV73_API 真 bug 已修: docstring 承诺 env, 实现也必须真读 env"""
    import dh_batch
    assert dh_batch.API == dh_batch.__dict__["SV73_API"]
    assert not hasattr(dh_batch, "ADL_API")       # 已收口到 AutoDLPool.balance
    assert set(dh_batch.ADH) == {"host", "port", "user", "password"}


def test_dh_batch_prod_target_fails_hard(monkeypatch):
    """生产坐标缺失 → 明确报错, 不静默走旧字面量"""
    import dh_batch
    monkeypatch.setattr(dh_batch, "PROD_HOST", "")
    monkeypatch.setattr(dh_batch, "PROD_CONTAINER", "")
    with pytest.raises(RuntimeError, match="ZX_PROD_SSH_HOST"):
        dh_batch._prod_target()
    monkeypatch.setattr(dh_batch, "PROD_HOST", "root@1.2.3.4")
    monkeypatch.setattr(dh_batch, "PROD_CONTAINER", "c")
    assert dh_batch._prod_target() == ("root@1.2.3.4", "c")


def test_dh_batch_wallet_delegates_to_pool(monkeypatch):
    """余额查询收口到 AutoDLPool.balance()(不再各存一份 API 常量)"""
    import dh_batch
    seen = []
    monkeypatch.setattr(AutoDLPool, "balance", lambda self: seen.append(self.pool) or 42.0)
    assert dh_batch.wallet_balance() == 42.0
    assert seen == ["dh"]


def test_debug_shells_are_thin():
    """adh_put/adh_upload 已降为 CLI 薄壳: 传输实现只在 AutoDLPool 一份"""
    for name in ("adh_put.py", "adh_upload.py"):
        src = (_BACKEND / name).read_text(encoding="utf-8")
        assert "AutoDLPool" in src, f"{name} 未改调 AutoDLPool"
        assert "paramiko" not in src, f"{name} 仍在自己直连 SSH"
        assert "use_lock=False" in src, f"{name} 缺调试轨不占锁纪律"
        assert "shutdown=False" in src, f"{name} 缺调试轨不自动关机纪律"


def test_env_example_documents_every_tuning_key():
    """C.9: .env.example 是新键的唯一文档载体, 漏一个运维就不知道能调"""
    doc = (_BACKEND / ".env.example").read_text(encoding="utf-8")
    for key in ("ADH_MIN_BALANCE", "ADH_ACQUIRE_TIMEOUT_S", "ADH_LOCK_EST_S",
                "ADH_LOCK_TTL_MULT", "ADH_REMOTE_PYTHON", "ADH_REDIS_URL",
                "ZX_PROD_SSH_HOST", "ZX_PROD_CONTAINER", "SV73_API",
                "ADH_SPEECH_PRO_UUIDS", "ADH_EVO_PRO_UUIDS", "ADH_PRO_UUIDS"):
        assert key in doc, f".env.example 缺 {key}"


# ============================================================
#  K. 真 Redis 往返(无 Redis 时自动跳过)
# ============================================================

def _real_redis():
    try:
        import redis
        url = (os.environ.get("ADH_REDIS_URL")
               or os.environ.get("REDIS_URL")
               or "redis://127.0.0.1:6379/0")
        c = redis.Redis.from_url(url, socket_connect_timeout=2,
                                 socket_timeout=2, decode_responses=True)
        c.ping()
        return c
    except Exception:
        return None


_REDIS = _real_redis()
_redis_only = [pytest.mark.redis,
               pytest.mark.skipif(_REDIS is None, reason="Redis 服务不可用")]


@pytest.mark.skipif(_REDIS is None, reason="Redis 服务不可用")
@pytest.mark.redis
def test_real_redis_lock_roundtrip():
    """真 Lua 解锁: token 比对成功才删(与 FakeRedis 行为一致性验证)"""
    ap._reset_redis()
    try:
        tok, busy = ap._try_lock("unit-test-uuid", 60)
        assert tok and busy is False
        assert ap._try_lock("unit-test-uuid", 60) == (None, True)
        assert ap.extend_lock("unit-test-uuid", tok, 90) is True
        assert ap._unlock("unit-test-uuid", "wrong-token") is False
        assert ap._unlock("unit-test-uuid", tok) is True
        assert ap._try_lock("unit-test-uuid", 60)[0]      # 已可重抢
        ap._unlock("unit-test-uuid", None)
    finally:
        _REDIS.delete(LOCK_PREFIX + "unit-test-uuid")
        ap._reset_redis()


@pytest.mark.skipif(_REDIS is None, reason="Redis 服务不可用")
@pytest.mark.redis
def test_real_redis_lock_key_has_ttl():
    """锁必须带 TTL: 进程崩了也要能自然过期, 不能永久占机"""
    ap._reset_redis()
    try:
        tok, _ = ap._try_lock("unit-test-ttl", 60)
        ttl = _REDIS.ttl(LOCK_PREFIX + "unit-test-ttl")
        assert 0 < ttl <= 60
        ap._unlock("unit-test-ttl", tok)
    finally:
        _REDIS.delete(LOCK_PREFIX + "unit-test-ttl")
        ap._reset_redis()
