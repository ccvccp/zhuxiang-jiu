import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, r'C:\backend')
for line in Path(r'C:\backend\.env').read_text(encoding='utf-8', errors='ignore').splitlines():
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

from repositories.product_repository import ProductRepository
from repositories.inventory_repository import InventoryRepository


async def main():
    pr = ProductRepository()
    ir = InventoryRepository()
    print('MODE redis=%s' % os.environ.get('STORE_MODE'))
    for _ in range(3):
        t = time.perf_counter()
        raw = await pr._redis_list_all()
        print('RAW_LIST %d %.1fms' % (len(raw or []), (time.perf_counter() - t) * 1000))
    ids = [p.get('product_id') for p in raw]
    for _ in range(3):
        t = time.perf_counter()
        m = await ir.get_many(ids)
        print('GET_MANY %d %.1fms' % (len(m), (time.perf_counter() - t) * 1000))
    for _ in range(2):
        t = time.perf_counter()
        out = await pr.list_all()
        print('LIST_ALL %d %.1fms' % (len(out), (time.perf_counter() - t) * 1000))
    for _ in range(2):
        t = time.perf_counter()
        hot = await pr.get_hot_products(6)
        print('HOT %d %.1fms' % (len(hot), (time.perf_counter() - t) * 1000))
    for _ in range(2):
        t = time.perf_counter()
        c = await pr.get_categories()
        print('CATS %d %.1fms' % (len(c), (time.perf_counter() - t) * 1000))


asyncio.run(main())