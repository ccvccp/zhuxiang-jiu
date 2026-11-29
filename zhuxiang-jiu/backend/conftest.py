"""pytest 全局配置:强制内存模式,保护现有测试不依赖 Redis

设计:
    - 测试通过 `from main import _mock_store` 直接修改内存字典
    - Phase 2 起, LOCK_MODE/STORE_MODE 默认值为 redis(生产优先)
    - 此处在 pytest 启动前强制覆盖为 asyncio, 确保测试走内存后端
    - 必须在 repositories.backend / core.locks 模块加载之前执行

Redis 集成测试通过 marker 单独标记, 在 CI 中用独立 job 运行:
    @pytest.mark.redis
"""

import contextlib
import os

import pytest

# 必须在导入 repositories.backend / core.locks 之前设置
# 否则这两个模块在 import 时会读取到 redis 默认值
os.environ["LOCK_MODE"] = "asyncio"
os.environ["STORE_MODE"] = "asyncio"

# compat 模式测试依赖旧头(X-Role: admin 直调模块管理端点),
# 显式开启头信任(生产默认剥离伪造身份头, 见 auth_middleware)
os.environ.setdefault("AUTH_COMPAT_TRUST_HEADERS", "1")


async def _close_shared_redis_clients():
    """丢弃跨事件循环的连接单例，并在当前循环内尽力关闭。"""
    import core.locks as locks
    import repositories.backend as backend

    for module in (backend, locks):
        client = module._redis_client
        module._redis_client = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


@pytest.fixture(autouse=True)
async def _isolate_redis_clients_between_tests():
    """pytest-asyncio 每个用例使用新循环，共享客户端不得跨用例复用。"""
    await _close_shared_redis_clients()
    yield
    await _close_shared_redis_clients()
