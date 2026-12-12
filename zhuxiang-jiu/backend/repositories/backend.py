"""存储后端选择器:根据 STORE_MODE 透明切换内存/Redis

设计:
    - STORE_MODE 优先级: STORE_MODE > LOCK_MODE > asyncio
      (单一环境变量 LOCK_MODE=redis 即可同时切换锁+存储)
    - 内存模式(默认): 直接操作 _mock_store 字典
    - Redis 模式: 通过 redis.asyncio 客户端持久化

兼容契约:
    - `from main import _mock_store` 仍可用(测试直接改字典)
    - Redis 模式下 Repository 不再读写 _mock_store
    - 测试通过 conftest.py 强制 STORE_MODE=asyncio 保证零改动
"""

import os

# REDIS_URL 在导入时读取(连接配置, 运行时不变)
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")

# NOTE: STORE_MODE 不再在模块级冻结, 改由 is_redis_mode() 动态读取
# 这样测试 fixture 可在运行时切换模式, 避免导入顺序污染

# Redis Key 前缀(避免与其他服务冲突)
KEY_PREFIX = "zhuxiang:"

# Redis 客户端单例(与 core/locks.py 共享配置, 独立连接池)
_redis_client = None
# P6-3: get_redis_client() 返回的单例代理(KEYS → SCAN)
_redis_proxy = None


class _ScanKeysProxy:
    """Redis 客户端代理: 把阻塞的 KEYS 换成增量 SCAN

    背景(2026-11-25 生产取证): 仓储层各 `_list()` 用
    `client.keys(pattern)` 枚举键; Redis 单线程执行 KEYS 期间
    阻塞全部请求, 实测单次 32~96ms、每分钟上百次(慢日志 60s
    窗口 128 条 ≈5.1s 阻塞, 占服务端 8.5% 时间), 表现为 API
    p95 偶发秒级尖刺。SCAN 为增量游标遍历, 不阻塞服务端;
    返回集合与 KEYS 等价(去重后返回 list)。其余属性/命令
    原样透传给真实客户端。
    """

    __slots__ = ("_client",)

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    async def keys(self, pattern: str = "*") -> list:
        found = {}
        async for key in self._client.scan_iter(
                match=pattern, count=5000):
            found[key] = None
        return list(found)


async def get_redis_client():
    """懒加载 Redis 连接(单例)

    与 core/locks.py 的 _get_redis_client 独立, 避免锁操作与数据操作互相阻塞。
    配置(REDIS_URL)共享, 确保连到同一 Redis 实例。
    """
    global _redis_client, _redis_proxy
    if _redis_client is None:
        import redis.asyncio as redis
        _redis_client = redis.from_url(
            REDIS_URL, decode_responses=True,
            # P6-4: 显式 RESP2(Redis 5.0 不支持 RESP3 HELLO); 读/连接
            # 超时让依赖故障快速失败, 不再无上限等待(实测 15s 尖刺)
            protocol=2, socket_timeout=5.0,
            socket_connect_timeout=2.0)
        _redis_proxy = _ScanKeysProxy(_redis_client)
    return _redis_proxy


def is_redis_mode() -> bool:
    """当前是否为 Redis 存储模式(动态读取环境变量)

    STORE_MODE 优先级: STORE_MODE > LOCK_MODE > asyncio
    每次调用实时读取, 避免 conftest.py 与 redis 测试的导入顺序污染。
    """
    mode = os.environ.get("STORE_MODE", os.environ.get("LOCK_MODE", "asyncio"))
    return mode == "redis"


def get_in_memory_store() -> dict:
    """获取内存后端单例(_mock_store)

    内存模式下 Repository 通过此函数访问数据,
    保持 `from main import _mock_store` 的测试契约。
    """
    from repositories.store import _mock_store
    return _mock_store


def _k(entity: str, *parts) -> str:
    """构造 Redis Key: zhuxiang:{entity}:{part1}:{part2}...

    例: _k("agent", 1) → "zhuxiang:agent:1"
        _k("inventory", "ZX42-2026L07") → "zhuxiang:inventory:ZX42-2026L07"
    """
    return KEY_PREFIX + entity + ":" + ":".join(str(p) for p in parts)


# GETDEL 需 Redis 6.2+; Redis 5.0 报 unknown command。回退 Lua 脚本保持
# 「取出即删除」的原子语义(一次性令牌/快照消费的防重放不降级)。
_GETDEL_LUA = (
    "local v = redis.call('get', KEYS[1]) "
    "if v then redis.call('del', KEYS[1]) end "
    "return v")


async def redis_getdel(client, key: str):
    """取出并删除 key(GETDEL); 服务端不支持时回退原子 Lua 脚本"""
    try:
        return await client.getdel(key)
    except Exception as exc:
        from redis.exceptions import ResponseError
        if (not isinstance(exc, ResponseError)
                or "unknown command" not in str(exc).lower()):
            raise
    return await client.eval(_GETDEL_LUA, 1, key)
