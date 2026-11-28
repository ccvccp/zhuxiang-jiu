"""商品详情图集(gallery)单元测试

覆盖(2026-10-19 图集功能):
  - 详情端点返回 images.main + images.gallery(42°经典 4 图: 正面/背面/瓶及盒/全套)
  - 图集契约: 全部相对路径 /images/products/ 前缀(进化清单 C4 防回归)
  - 图集产物落库: master 图存在于站点镜像 images/products/(规范 B2/F4)
  - 全商品主图相对路径(禁止外链 mchost)
  - Redis 序列化往返: gallery 嵌套 JSON 经 serialize/deserialize 无损

运行: pytest test_product_gallery.py -v
"""

import json
import os

import pytest
from fastapi.testclient import TestClient

from main import app, _mock_store
from repositories.store import reset_store

client = TestClient(app)

PID_CLASSIC_42 = "ZX42-2026L07"   # 经典 42°(图集主商品)
PID_CLASSIC_52 = "ZX52-2026L08"   # 经典 52°(单图商品)

# 站点镜像目录(规范: 新图必须三处齐, 镜像为其中之一)
SITE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMG_DIR = os.path.join(SITE_ROOT, "images", "products")


@pytest.fixture(autouse=True)
def _reset_product_store():
    """每个测试前重置 store 到初始状态"""
    reset_store()
    yield


def _detail(pid):
    res = client.get(f"/api/product/{pid}")
    assert res.status_code == 200
    body = res.json()
    return body.get("product") or body


# ============================================================
# 42° 经典图集结构
# ============================================================

class TestClassic42Gallery:
    def test_gallery_has_three_shots(self):
        """图集 = 背面/瓶及盒/全套包装 三张实拍处理图"""
        images = _detail(PID_CLASSIC_42)["images"]
        assert images["main"] == "/images/products/zx42-classic-front.jpg"
        assert images["gallery"] == [
            "/images/products/zx42-classic-back.jpg",
            "/images/products/zx42-classic-box.jpg",
            "/images/products/zx42-classic-fullset.jpg",
        ]

    def test_gallery_paths_relative(self):
        """[C4 防回归] 图集全部相对路径, 禁止绝对域名(未备案侧 HTTPS 被拦事故)"""
        images = _detail(PID_CLASSIC_42)["images"]
        for url in [images["main"]] + images["gallery"]:
            assert url.startswith("/images/products/"), url
            assert "://" not in url, url

    def test_gallery_files_exist_in_site_mirror(self):
        """[F4] 图集产物已同步站点镜像(前端注入补丁取图依赖线上同名文件)"""
        images = _detail(PID_CLASSIC_42)["images"]
        for url in [images["main"]] + images["gallery"]:
            path = os.path.join(IMG_DIR, os.path.basename(url))
            assert os.path.isfile(path), f"镜像缺图: {path}"

    def test_single_image_product_empty_gallery_ok(self):
        """单图商品(52°经典) gallery 为空数组且不报错(前端不渲染缩略条)"""
        images = _detail(PID_CLASSIC_52)["images"]
        assert images["main"] == "/images/products/zx52-classic-front.jpg"
        assert images["gallery"] == []


# ============================================================
# 全商品主图契约
# ============================================================

class TestAllProductsImageContract:
    def test_every_main_image_is_relative(self):
        """[C4] 13 款商品 main 图全部相对路径"""
        res = client.get("/api/product/list?page=1&page_size=50")
        products = res.json()["products"]
        assert len(products) >= 13
        for p in products:
            img = (p.get("images") or {}).get("main") or p.get("image") or ""
            assert img.startswith("/images/products/"), f"{p.get('product_id')}: {img}"

    def test_no_external_image_host(self):
        """[C4] 禁止外链 mchost 占位图回归(生成 API 已退化事故)"""
        res = client.get("/api/product/list?page=1&page_size=50")
        for p in res.json()["products"]:
            img = (p.get("images") or {}).get("main") or p.get("image") or ""
            assert "mchost" not in img, f"{p.get('product_id')}: {img}"


# ============================================================
# Redis 序列化往返(gallery 嵌套 JSON 无损)
# ============================================================

class TestGallerySerialization:
    def test_roundtrip_preserves_gallery(self):
        """serialize→deserialize 往返 gallery 结构无损(Redis hash 契约)"""
        from repositories.product_repository import ProductRepository
        repo = ProductRepository.__new__(ProductRepository)  # 仅用序列化方法
        product = _detail(PID_CLASSIC_42)
        restored = repo._deserialize_product(repo._serialize_product(product))
        assert restored["images"] == product["images"]
        assert restored["images"]["gallery"] == product["images"]["gallery"]

    def test_serialize_gallery_is_json_string(self):
        """hash 字段形态: images 为合法 JSON 字符串(Redis 直读兼容)"""
        from repositories.product_repository import ProductRepository
        repo = ProductRepository.__new__(ProductRepository)
        product = _detail(PID_CLASSIC_42)
        mapping = repo._serialize_product(product)
        assert isinstance(mapping["images"], str)
        parsed = json.loads(mapping["images"])
        assert len(parsed["gallery"]) == 3
