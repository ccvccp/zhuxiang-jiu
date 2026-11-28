# -*- coding: utf-8 -*-
"""内存版 Redis 测试替身。

只实现本项目用到的命令面: 计数(incr/incrby)、读写(get/set/delete)、
过期(expire)、哈希(hincrby/hgetall)、流(xadd/xrevrange)。

刻意不做真实过期淘汰: 测试关心的是"键值语义正确",
TTL 只记录在 ttl 字典里供断言, 不参与淘汰, 避免用例随墙钟抖动。
"""
from __future__ import annotations


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, int]] = {}
        self.ttl: dict[str, int] = {}
        self.streams: list[tuple[str, dict[str, str]]] = []
        self._seq = 0

    # ------------------------------------------------------------ 字符串
    def get(self, key: str):
        return self.kv.get(key)

    def set(self, key: str, value, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.kv:
            return None
        self.kv[key] = value if isinstance(value, str) else str(value)
        if ex is not None:
            self.ttl[key] = int(ex)
        return True

    def incr(self, key: str) -> int:
        return self.incrby(key, 1)

    def incrby(self, key: str, amount: int) -> int:
        current = int(self.kv.get(key) or 0) + int(amount)
        self.kv[key] = str(current)
        return current

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            for store in (self.kv, self.hashes):
                if key in store:
                    del store[key]
                    removed += 1
        return removed

    def expire(self, key: str, seconds: int) -> bool:
        self.ttl[key] = int(seconds)
        return True

    # ------------------------------------------------------------ 哈希
    def hincrby(self, key: str, field: str, amount: int) -> int:
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + int(amount)
        return bucket[field]

    def hgetall(self, key: str) -> dict[str, int]:
        return dict(self.hashes.get(key, {}))

    # ------------------------------------------------------------ 流
    def xadd(self, key: str, fields: dict, maxlen: int | None = None, approximate: bool = True) -> str:
        self._seq += 1
        event_id = f"{self._seq}-0"
        self.streams.append((event_id, {str(k): str(v) for k, v in fields.items()}))
        if maxlen is not None and len(self.streams) > int(maxlen):
            self.streams = self.streams[-int(maxlen):]
        return event_id

    def xrevrange(self, key: str, count: int | None = None):
        rows = list(reversed(self.streams))
        return rows[: int(count)] if count else rows

    # ------------------------------------------------------------ 测试辅助
    def reset(self) -> None:
        self.kv.clear()
        self.hashes.clear()
        self.ttl.clear()
        self.streams.clear()
        self._seq = 0
