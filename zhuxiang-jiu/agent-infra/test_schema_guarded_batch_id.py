"""批次号生成器(Schema 守卫版)测试: 属性测试 + 边界 + Result 契约

运行: python -m pytest agent-infra/test_schema_guarded_batch_id.py -v
"""
import os
import random
import re
import string
import sys
from datetime import datetime

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from schema_guarded_batch_id import (  # noqa: E402
    BatchIdInput, Result, safe_zhu_xiang_batch_id, zhu_xiang_batch_id,
)

FORMAT_RE = re.compile(r"^([A-Z][A-Z0-9-]{0,9})-(\d{14})-([A-Z0-9]{3})$")


def random_valid_prefix(rng: random.Random) -> str:
    head = rng.choice(string.ascii_uppercase)
    tail_len = rng.randint(0, 6)
    tail = "".join(rng.choice(string.ascii_uppercase + string.digits + "-")
                   for _ in range(tail_len))
    return head + tail


class TestFormatContract:
    """属性测试: 合法输入 1000 组, 输出始终符合格式契约(历史 3% 错误率的回归防线)"""

    def test_property_format_1000_runs(self):
        rng = random.Random(20261019)  # 确定性种子(purity 可复现)
        for _ in range(1000):
            prefix = random_valid_prefix(rng)
            ts = datetime(rng.randint(2020, 2099), rng.randint(1, 12),
                          rng.randint(1, 28), rng.randint(0, 23),
                          rng.randint(0, 59), rng.randint(0, 59))
            r = zhu_xiang_batch_id({"prefix": prefix, "timestamp": ts})
            assert r.ok, f"合法输入被拒: {prefix} {ts}"
            m = FORMAT_RE.match(r.data)
            assert m, f"格式违约: {r.data}"
            assert m.group(1) == prefix
            assert m.group(2) == ts.strftime("%Y%m%d%H%M%S")

    def test_known_vector(self):
        """已知向量(黄金样本, 防算法漂移)"""
        r = zhu_xiang_batch_id({"prefix": "ZX", "timestamp": datetime(2026, 10, 19, 9, 30, 0)})
        assert r.ok and r.data.startswith("ZX-20261019093000-")
        assert FORMAT_RE.match(r.data)


class TestPurity:
    """纯函数契约: 相同输入相同输出; 不读环境状态"""

    def test_deterministic(self):
        args = {"prefix": "N", "timestamp": datetime(2026, 5, 1, 12, 0, 0)}
        assert (zhu_xiang_batch_id(args).data
                == zhu_xiang_batch_id(dict(args)).data)

    def test_checksum_deterministic_no_random(self):
        a = zhu_xiang_batch_id({"prefix": "B01", "timestamp": datetime(2026, 1, 1)})
        b = zhu_xiang_batch_id({"prefix": "B01", "timestamp": datetime(2026, 1, 1)})
        assert a.data == b.data


class TestSchemaGuard:
    """L3 运行时守卫: 非法输入被前置拦截"""

    @pytest.mark.parametrize("bad_prefix", ["", "zx", "1X", "x", "Z" * 11, "ZX_1", "中"])
    def test_invalid_prefix_rejected(self, bad_prefix):
        r = safe_zhu_xiang_batch_id({"prefix": bad_prefix,
                                     "timestamp": datetime(2026, 1, 1)})
        assert not r.ok and r.data is None
        assert "prefix" in r.error  # 可定位上下文

    def test_timestamp_out_of_range(self):
        r = safe_zhu_xiang_batch_id({"prefix": "ZX",
                                     "timestamp": datetime(2019, 1, 1)})
        assert not r.ok and "timestamp" in r.error

    def test_missing_field_located(self):
        r = safe_zhu_xiang_batch_id({"prefix": "ZX"})
        assert not r.ok and "timestamp" in r.error


class TestResultContract:
    def test_result_shape(self):
        ok = zhu_xiang_batch_id({"prefix": "ZX", "timestamp": datetime(2026, 1, 1)})
        assert isinstance(ok, Result) and ok.ok is True and ok.data
        bad = safe_zhu_xiang_batch_id({"prefix": "?"})
        assert bad.ok is False and bad.error

    def test_model_accepts_typed_dict_input(self):
        """schema-mirror: TypedDict 字典与 Pydantic 模型双入口等价"""
        via_dict = zhu_xiang_batch_id({"prefix": "D", "timestamp": datetime(2026, 2, 2)})
        via_model = zhu_xiang_batch_id(BatchIdInput(prefix="D", timestamp=datetime(2026, 2, 2)))
        assert via_dict.data == via_model.data
