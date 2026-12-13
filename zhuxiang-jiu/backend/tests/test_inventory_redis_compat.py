import pytest

from repositories.backend import _k
from repositories.product_repository import ProductRepository, _initial_products
from repositories.store import _build_initial_inventory
from scripts.seed_redis import seed_products


class FakePipeline:
    def __init__(self, client):
        self.client = client
        self.keys = []

    def hgetall(self, key):
        self.keys.append(key)

    async def execute(self):
        return [await self.client.hgetall(key) for key in self.keys]


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.ids = set()
        self.strings = {}
        self.calls = []

    async def hset(self, key, mapping):
        self.calls.append(("hset", key))
        self.hashes[key] = dict(mapping)

    async def hgetall(self, key):
        self.calls.append(("hgetall", key))
        return dict(self.hashes.get(key, {}))

    async def sadd(self, key, *values):
        self.calls.append(("sadd", key, *values))
        self.ids.update(values)

    async def smembers(self, key):
        self.calls.append(("smembers", key))
        return set(self.ids)

    async def get(self, key):
        self.calls.append(("get", key))
        return self.strings.get(key)

    async def set(self, key, value):
        self.calls.append(("set", key, value))
        self.strings[key] = str(value)

    async def delete(self, key):
        self.calls.append(("delete", key))
        self.hashes.pop(key, None)

    async def keys(self, pattern):
        self.calls.append(("keys", pattern))
        return list(self.hashes)

    def pipeline(self, transaction=False):
        self.calls.append(("pipeline", transaction))
        return FakePipeline(self)


def test_initial_inventory_contains_classic_45_and_52():
    inventory = _build_initial_inventory()
    assert inventory["ZX45-2026L05"] == {"stock": 300, "reserved": 0}
    assert inventory["ZX52-2026L08"] == {"stock": 300, "reserved": 0}
    assert inventory["ZX42-2026L05"] == {"stock": 300, "reserved": 0}


async def test_seed_products_registers_every_product_id_in_index():
    client = FakeRedis()
    count = await seed_products(client)
    expected_ids = {product["product_id"] for product in _initial_products()}
    assert count == len(expected_ids)
    assert client.ids == expected_ids


async def test_save_product_registers_product_id_in_index(monkeypatch):
    client = FakeRedis()

    async def get_client():
        return client

    monkeypatch.setattr("repositories.product_repository.get_redis_client", get_client)
    monkeypatch.setattr("repositories.product_repository.is_redis_mode", lambda: True)
    repository = ProductRepository()
    await repository.save_product({"product_id": "ZX45-2026L05", "name": "经典45度"})
    assert "ZX45-2026L05" in client.ids


async def test_redis_list_all_uses_id_index_and_pipeline_not_keys(monkeypatch):
    client = FakeRedis()
    expected_ids = {"ZX45-2026L05", "ZX52-2026L08"}
    client.ids = set(expected_ids)
    client.strings[_k("product_index", "ready")] = "1"
    for product_id in expected_ids:
        client.hashes[_k("product", product_id)] = {"product_id": product_id}

    async def get_client():
        return client

    monkeypatch.setattr("repositories.product_repository.get_redis_client", get_client)
    repository = ProductRepository()
    products = await repository._redis_list_all()
    assert {product["product_id"] for product in products} == expected_ids
    assert not any(call[0] == "keys" for call in client.calls)
    assert any(call[0] == "pipeline" for call in client.calls)


async def test_redis_list_all_legacy_excludes_index_key_and_rebuilds_index():
    client = FakeRedis()
    client.hashes = {
        _k("product", "ZX45-2026L05"): {"product_id": "ZX45-2026L05"},
        _k("product", "categories"): {},
        _k("product", "reviews", "ZX45-2026L05"): {},
        _k("product", "ids"): {},
    }
    repository = ProductRepository()
    products = await repository._redis_list_all_legacy(client)
    assert products == [{"product_id": "ZX45-2026L05"}]
    assert client.ids == {"ZX45-2026L05"}
    assert client.strings[_k("product_index", "ready")] == "1"
    called_keys = [call[1] for call in client.calls if call[0] == "hgetall"]
    assert called_keys == [_k("product", "ZX45-2026L05")]
