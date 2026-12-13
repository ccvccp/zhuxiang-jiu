"""真实 Redis 库存与产品索引兼容验收。

仅在显式提供本机隔离 Redis 时运行；每个用例清空独立 DB，禁止连接非本机实例。
"""

import os
from urllib.parse import urlparse

import pytest
import redis.asyncio as redis

from repositories.backend import _k
from repositories.product_repository import ProductRepository, _initial_products
from scripts import seed_redis as seed_script
from scripts.seed_redis import seed_inventory, seed_products, verify_seed

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL")
INDEX_READY_KEY = _k("product_index", "ready")

pytestmark = [
    pytest.mark.redis,
    pytest.mark.skipif(not TEST_REDIS_URL, reason="未提供隔离 TEST_REDIS_URL"),
]


@pytest.fixture
async def redis_client():
    parsed = urlparse(TEST_REDIS_URL)
    assert os.environ.get("TEST_REDIS_ISOLATED") == "YES"
    assert parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    assert parsed.port != 6379
    client = redis.from_url(TEST_REDIS_URL, decode_responses=True, protocol=2)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


def _commands(stats: dict) -> set[str]:
    return {name for name in stats if name.startswith("cmdstat_")}


def _use_client(monkeypatch, client):
    async def get_client():
        return client

    monkeypatch.setattr("repositories.product_repository.get_redis_client", get_client)


async def test_seed_products_reconciles_then_uses_index_without_keys(
        redis_client, monkeypatch):
    expected_ids = {product["product_id"] for product in _initial_products()}
    count = await seed_products(redis_client)
    assert count == len(expected_ids)
    assert await redis_client.smembers(_k("product", "ids")) == expected_ids

    _use_client(monkeypatch, redis_client)
    repository = ProductRepository()
    products = await repository._redis_list_all()
    assert {product["product_id"] for product in products} == expected_ids
    assert await redis_client.get(INDEX_READY_KEY) == "1"

    await redis_client.config_resetstat()
    products = await repository._redis_list_all()
    stats = await redis_client.info("commandstats")
    commands = _commands(stats)
    assert {product["product_id"] for product in products} == expected_ids
    assert "cmdstat_keys" not in commands
    assert "cmdstat_smembers" in commands
    assert stats["cmdstat_hgetall"]["calls"] >= len(expected_ids)


async def test_save_product_registers_id_in_real_redis_index(
        redis_client, monkeypatch):
    _use_client(monkeypatch, redis_client)
    monkeypatch.setattr("repositories.product_repository.is_redis_mode", lambda: True)
    repository = ProductRepository()
    await repository.save_product({"product_id": "ZX45-2026L05", "name": "经典45度"})
    assert await redis_client.smembers(_k("product", "ids")) == {"ZX45-2026L05"}

    await redis_client.set(INDEX_READY_KEY, "1")
    await redis_client.config_resetstat()
    products = await repository._redis_list_all()
    commands = _commands(await redis_client.info("commandstats"))
    assert products == [{"product_id": "ZX45-2026L05", "name": "经典45度"}]
    assert "cmdstat_keys" not in commands
    assert "cmdstat_smembers" in commands


async def test_missing_index_falls_back_filters_legacy_keys_and_self_heals(
        redis_client, monkeypatch):
    expected_ids = {"ZX45-2026L05", "ZX52-2026L08"}
    for product_id in expected_ids:
        await redis_client.hset(
            _k("product", product_id),
            mapping={"product_id": product_id, "name": f"商品 {product_id}"},
        )
    await redis_client.set(_k("product", "categories"), "legacy-categories")
    await redis_client.set(_k("product", "reviews", "ZX45-2026L05"), "legacy-reviews")
    await redis_client.set(_k("product", "review", "ZX45-2026L05"), "legacy-review")

    _use_client(monkeypatch, redis_client)
    repository = ProductRepository()
    await redis_client.config_resetstat()
    legacy_products = await repository._redis_list_all()
    legacy_stats = await redis_client.info("commandstats")
    assert {product["product_id"] for product in legacy_products} == expected_ids
    assert legacy_stats["cmdstat_keys"]["calls"] == 1
    assert await redis_client.smembers(_k("product", "ids")) == expected_ids
    assert await redis_client.get(INDEX_READY_KEY) == "1"

    await redis_client.config_resetstat()
    indexed_products = await repository._redis_list_all()
    indexed_commands = _commands(await redis_client.info("commandstats"))
    assert {product["product_id"] for product in indexed_products} == expected_ids
    assert "cmdstat_keys" not in indexed_commands
    assert "cmdstat_smembers" in indexed_commands


async def test_partial_index_is_reconciled_before_first_indexed_read(
        redis_client, monkeypatch):
    historical_ids = {"ZX45-2026L05", "ZX52-2026L08"}
    for product_id in historical_ids:
        await redis_client.hset(
            _k("product", product_id), mapping={"product_id": product_id})
    _use_client(monkeypatch, redis_client)
    monkeypatch.setattr("repositories.product_repository.is_redis_mode", lambda: True)
    repository = ProductRepository()
    await repository.save_product({"product_id": "ZX53-2026N10"})
    assert await redis_client.smembers(_k("product", "ids")) == {"ZX53-2026N10"}

    expected_ids = historical_ids | {"ZX53-2026N10"}
    products = await repository._redis_list_all()
    assert {product["product_id"] for product in products} == expected_ids
    assert await redis_client.smembers(_k("product", "ids")) == expected_ids
    assert await redis_client.get(INDEX_READY_KEY) == "1"

    await redis_client.config_resetstat()
    products = await repository._redis_list_all()
    commands = _commands(await redis_client.info("commandstats"))
    assert {product["product_id"] for product in products} == expected_ids
    assert "cmdstat_keys" not in commands
    assert "cmdstat_smembers" in commands


async def test_full_seed_verify_count_and_ready_marker(
        redis_client, monkeypatch):
    monkeypatch.setattr(seed_script, "REDIS_URL", TEST_REDIS_URL)
    assert await seed_script.seed(force=True) == 0
    expected_count = len(_initial_products())
    verification = await verify_seed(redis_client)
    assert (verification["products_count"], await redis_client.get(INDEX_READY_KEY)) == (
        expected_count, "1")

    _use_client(monkeypatch, redis_client)
    await redis_client.config_resetstat()
    products = await ProductRepository()._redis_list_all()
    commands = _commands(await redis_client.info("commandstats"))
    assert len(products) == expected_count
    assert "cmdstat_keys" not in commands


async def test_seed_inventory_restores_new_and_historical_keys(redis_client):
    await seed_inventory(redis_client)
    expected = {
        "ZX45-2026L05": {"stock": "300", "reserved": "0"},
        "ZX52-2026L08": {"stock": "300", "reserved": "0"},
        "ZX42-2026L05": {"stock": "300", "reserved": "0"},
    }
    for product_id, expected_data in expected.items():
        assert await redis_client.hgetall(_k("inventory", product_id)) == expected_data
