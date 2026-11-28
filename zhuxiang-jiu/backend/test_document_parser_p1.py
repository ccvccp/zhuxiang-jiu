"""多模态文档解析 · P1 测试(落库层与观测面: 镜像/台账/PG 状态机/9 个 GET 端点)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_document_parser_p1.py -q -o log_cli=false

与 P0 的分工(不重复覆盖, 否则一处改动要改两个文件):
    p0 = 解析内核: 能力探测 / make_block / 路径白名单 / G1-G6 / fail-closed / OCR 编排
    p1 = 存储与出口: blocks_to_omni_rows → 镜像 upsert → parse_ledger → PG 四态
         → routes 的响应外壳、枚举白名单、参数校验、只读承诺

★ 夹具铁律(实测踩过的假失败): DOCPARSE_PG_DSN / DOCPARSE_PG_ENABLED 一律 delenv,
    **绝不 setenv("off")**。_pg_dsn() 里「显式关闭」优先于「DSN 是否存在」, 若夹具
    把 ENABLED 设成 off, 则「配了 DSN 但驱动缺失 → unavailable」这条分支永远走不到,
    state 恒为 disabled, 对应用例必然假失败。
"""
import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.document_parser_service as dps
import services.document_store_service as store
from routes.document_parser_routes import register_document_parser_routes

# routes 前缀: 只读承诺的判定范围(见 test_routes_expose_no_write_endpoints)
_PREFIX = "/api/docparse"
_FAKE_DSN = "postgresql://localhost:5432/db"


@pytest.fixture()
def docparse_home(tmp_path, monkeypatch):
    """硬隔离: DB 落 tmp_path, 并清掉一切会改变判定分支的 env

    不设 DOCPARSE_HOME 会写进 d:\\网站架构设计\\.trae\\docparse.db(store.home()
    回落到 repo 上上级), 测试跑一次就污染工作区一次。
    """
    monkeypatch.setenv("DOCPARSE_HOME", str(tmp_path))
    for key in (dps._ENV_MAX_PAGES, dps._ENV_OCR_LANG, dps._ENV_OCR_DPI,
                dps._ENV_TABLE_STRATEGY, dps._ENV_ENABLE_OCR, dps._ENV_HYBRID_OCR,
                dps._ENV_WINOCR_LANG, dps._ENV_ALLOW_ROOTS, dps._ENV_TESSERACT_CMD,
                store._ENV_PG_DSN, store._ENV_PG_ENABLED):
        monkeypatch.delenv(key, raising=False)
    # 显式建表: 生产路径由 register_document_parser_routes / store_document 建表,
    # 而本文件大量直调 mirror_rows / record_parse / status 等低层函数, 不走那两条
    # 路径。不建表则首个直调用例报 "no such table", 且 ledger 的自愈会顺带把表
    # 建出来 —— 于是「谁先跑」决定「谁失败」, 是典型的测试顺序耦合。
    store.init_db()
    yield tmp_path


def _client(home):
    """只装配 docparse 路由的空 app: 不 import main, 避免把整个后端拖进测试"""
    assert home is not None  # 夹具没生效就别跑, 否则会写脏仓库根的 DB
    app = FastAPI()
    register_document_parser_routes(app)
    return TestClient(app)


# =================================================================== 夹具数据
def _blocks() -> list[dict]:
    """text / table / ocr_text / blank_page 各一 —— 前三者落库, 空白页必须被丢"""
    return [
        dps.make_block(dps.BLOCK_TEXT, 1, "合同编号 ZX-2026-001", dps.TEXT_CONFIDENCE,
                       source_uri="oss://docs/a.pdf", source_id="contract_a"),
        dps.make_block(dps.BLOCK_TABLE, 1, [["项目", "金额"], ["服务费", "128000"]],
                       dps.TABLE_CONFIDENCE, source_uri="oss://docs/a.pdf",
                       source_id="contract_a", table_index=0),
        dps.make_block(dps.BLOCK_OCR_TEXT, 2, "盖章页扫描件文字", 0.71,
                       source_uri="oss://docs/a.pdf", source_id="contract_a"),
        dps.make_block(dps.BLOCK_BLANK, 3, "", 0.0,
                       source_uri="oss://docs/a.pdf", source_id="contract_a"),
    ]


def _meta(parse_id: str, **over) -> dict:
    """一份「解析成功」的 meta 骨架; over 用于造失败/降级样本"""
    meta = {
        "parse_id": parse_id, "request_id": "req-p1", "tenant_id": "default",
        "source_id": "contract_a", "source_uri": "oss://docs/a.pdf",
        "success": True, "doc_parse": "TEXT_LAYER", "page_count": 3,
        "parsed_pages": 3, "truncated": False, "text_backend": "pymupdf",
        "table_backend": "pdfplumber", "ocr_engine": "", "ocr_pages": 0,
        "blank_pages": 1, "table_count": 1, "block_count": 4,
        "confidence_min": 0.71, "elapsed_ms": 1200,
        "parsed_at": store.utcnow(), "errors": [], "degraded": [],
    }
    meta.update(over)
    return meta


def _mirror(parse_id: str = "p1-mirror") -> list[dict]:
    """走一遍 blocks → rows → 镜像, 返回原始 rows(写 PG 复用同一批)"""
    rows = dps.blocks_to_omni_rows(_blocks())
    store.mirror_rows(rows, parse_id=parse_id)
    return rows


def _fake_driver(monkeypatch, *, boom: Exception | None = None) -> list:
    """打桩 _pg_driver: 本机零 PG 驱动, OK/ERROR 两条分支只能靠假驱动验

    sink 收集 (sql, params) 以便断言列序与占位符个数(硬规则⑤: 值一律走 params)。
    """
    sink: list[tuple[str, list]] = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def executemany(self, sql, params):
            sink.append((sql, list(params)))

    class _Conn:
        def cursor(self):
            return _Cur()

        def commit(self):
            sink.append(("commit", []))

        def close(self):
            sink.append(("close", []))

    class _Mod:
        def connect(self, dsn):
            sink.append(("connect", [dsn]))
            if boom is not None:
                raise boom
            return _Conn()

    monkeypatch.setattr(store, "_pg_driver", lambda: (_Mod(), "psycopg"))
    return sink


# =============================================== A 组: 只读承诺与响应外壳
def test_routes_expose_no_write_endpoints(docparse_home):
    """安全硬规则强制项②: 9 个端点全为 GET, 不得新增写端点

    匿名可达的 POST /parse 等于送出一个免费的 CPU/IO 放大器(200 页扫描件
    分钟级 OCR), 循环请求就能打满线程池拖垮同一 app 上的主服务。
    """
    c = _client(docparse_home)
    found = [(r.path, m) for r in c.app.routes for m in getattr(r, "methods", set())
             if r.path.startswith(_PREFIX)]
    assert len(found) == 9
    assert {m for _, m in found} == {"GET"}


def test_observation_endpoints_all_200_with_declared_envelope(docparse_home):
    """外壳差异是契约不是实现细节: 裸返回 / {success,data} / {success,data,count}"""
    c = _client(docparse_home)
    assert c.get(f"{_PREFIX}/capability").status_code == 200
    assert len(c.get(f"{_PREFIX}/capability").json()) == 12

    st = c.get(f"{_PREFIX}/status").json()
    assert set(st) == {"success", "checked_at", "parser", "store", "pg"}
    assert len(st["parser"]) == 10
    assert st["store"]["db_exists"] is True

    for path, keys in ((f"{_PREFIX}/pg", {"success", "data"}),
                       (f"{_PREFIX}/stats", {"success", "data"}),
                       (f"{_PREFIX}/knowledge/counts", {"success", "data"})):
        body = c.get(path).json()
        assert set(body) == keys, path
        assert body["success"] is True

    for path in (f"{_PREFIX}/parses", f"{_PREFIX}/knowledge", f"{_PREFIX}/ledger"):
        body = c.get(path).json()
        assert set(body) == {"success", "data", "count"}, path
        assert body["count"] == len(body["data"])


def test_enum_params_reject_unknown_values_with_400_not_500(docparse_home):
    """_check_enum 必须在 try 外: 否则 400 会被 _handle 吞成 500, 排障时
    看起来像服务端崩了而不是入参写错了"""
    c = _client(docparse_home)
    r = c.get(f"{_PREFIX}/parses", params={"doc_parse": "BOGUS"})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("doc_parse_invalid:")

    r = c.get(f"{_PREFIX}/ledger", params={"event": "drop_table"})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("event_invalid:")

    # 白名单内的值必须放行(含空值=不过滤)
    assert c.get(f"{_PREFIX}/parses", params={"doc_parse": "TEXT_LAYER"}).status_code == 200
    assert c.get(f"{_PREFIX}/ledger", params={"event": "pg_skip"}).status_code == 200


def test_fastapi_range_guards_return_422(docparse_home):
    """越界参数由 FastAPI 拦在 422, 不进服务层(SQL 不被无意义地打一遍)"""
    c = _client(docparse_home)
    assert c.get(f"{_PREFIX}/parses", params={"limit": 0}).status_code == 422
    assert c.get(f"{_PREFIX}/parses", params={"success": 2}).status_code == 422
    assert c.get(f"{_PREFIX}/knowledge", params={"min_page": 0}).status_code == 422
    assert c.get(f"{_PREFIX}/ledger", params={"limit": 99999}).status_code == 422


def test_parse_detail_404_for_unknown_id(docparse_home):
    """查不到与查出错必须可区分: 404 是「没这批」, 500 才是「炸了」"""
    c = _client(docparse_home)
    r = c.get(f"{_PREFIX}/parses/no-such-parse-id")
    assert r.status_code == 404
    assert r.json()["detail"] == "parse_not_found"


def test_parse_detail_returns_meta_and_knowledge_rows(docparse_home):
    """G3 块级溯源: 单次解析详情必须带回该批次落进镜像的行(恰 6 列)"""
    out = store.store_document(_blocks(), _meta("p1-detail"))
    assert out["success"] is True
    body = _client(docparse_home).get(f"{_PREFIX}/parses/p1-detail").json()["data"]
    assert body["success"] is True
    assert body["meta"]["doc_parse"] == "TEXT_LAYER"
    assert len(body["knowledge_rows"]) == 3
    for row in body["knowledge_rows"]:
        assert set(row) == {"id", "block_id", "source_type", "page_no",
                            "pg_synced", "created_at"}


# =============================================== B 组: store_document 主路径
def test_store_document_mirrors_rows_and_ledgers_both_events(docparse_home):
    """一站式落库返回 7 键; blank_page 不是知识, 必须被丢(否则污染召回)"""
    out = store.store_document(_blocks(), _meta("p1-main"), request_id="req-p1")
    assert set(out) == {"success", "parse_id", "rows", "mirrored", "pg", "recorded", "error"}
    assert out["success"] is True
    assert out["parse_id"] == "p1-main"
    assert (out["rows"], out["mirrored"], out["recorded"], out["error"]) == (3, 3, True, "")
    assert store.knowledge_count() == 3

    assert [e["event"] for e in store.list_ledger(event="mirror")] == ["mirror"]
    assert store.list_ledger(event="mirror")[0]["detail"] == "mirrored=3"
    parse_events = store.list_ledger(event="parse")
    assert parse_events[0]["verdict"] == "correct"
    assert parse_events[0]["detail"] == (
        "doc_parse=TEXT_LAYER blocks=4 mirrored=3 pg=0/disabled")


def test_store_document_is_idempotent_by_content_key(docparse_home):
    """主键是内容键而非 block_id: 同一份文档解析 N 次只留 1 份块

    没有这条, 知识库会按解析次数线性堆重复块, 召回被稀释、计数无意义。
    """
    first = store.store_document(_blocks(), _meta("p1-idem-1"))
    second = store.store_document(_blocks(), _meta("p1-idem-2"))
    assert (first["mirrored"], second["mirrored"]) == (3, 3)
    assert store.knowledge_count() == 3

    rows = store.list_knowledge(parse_id="p1-idem-2")
    assert len(rows) == 3
    assert store.list_knowledge(parse_id="p1-idem-1") == []
    # 原 block_id 仍在档(G3), 且已指向最新一次解析
    assert all(len(r["block_id"]) == 36 for r in rows)
    assert all(len(r["id"]) == 64 for r in rows)


def test_normalize_row_swaps_uuid_for_content_key_and_drops_vectors(docparse_home):
    """normalize_row 的四个承诺: 换主键 / 留 block_id / 丢向量列 / tags 转 JSON

    向量列一律不写: 伪造 1024 维随机数塞进 hnsw 索引, 比留空危害大得多 ——
    它会以「看起来有向量」的姿态参与近邻检索。
    """
    raw = dps.blocks_to_omni_rows(_blocks())[1]  # table 块, 带 content_html
    norm = store.normalize_row(raw, parse_id="p1-norm")
    assert norm["id"] == store.content_key(raw)
    assert len(norm["id"]) == 64
    assert norm["block_id"] == raw["id"]
    assert norm["parse_id"] == "p1-norm"
    assert norm["embedding_status"] == "pending"
    for k in ("embedding_text", "embedding_image", "embedding_audio", "embedding_video"):
        assert k not in norm
    assert json.loads(norm["risk_tags_json"]) == raw["risk_tags"]
    assert "risk_tags" not in norm
    assert raw["id"] == norm["block_id"]  # 入参未被就地改写(调用方还要拿它写 PG)
    # 表格块必须带 HTML(下游可直接渲染), 文本块留空
    assert norm["content_html"].startswith("<table")


def test_store_document_empty_blocks_degrades_explicitly(docparse_home):
    """空 blocks 不是「静默少写」: pg.error 显式标 no_rows, 台账照记

    语义取舍: 一份全空白文档确实没有可入库的知识, 镜像 0 行 == 应写 0 行,
    故 success 仍为 True; 「文档没解析出东西」由 doc_parse=FAILED_NO_TEXT
    在台账里表达, 不由落库层的 success 表达。
    """
    out = store.store_document([], _meta("p1-empty", doc_parse="FAILED_NO_TEXT",
                                         block_count=1, blank_pages=1))
    assert (out["rows"], out["mirrored"], out["recorded"]) == (0, 0, True)
    assert out["pg"] == {"ok": False, "written": 0, "status": "disabled", "error": "no_rows"}
    assert store.knowledge_count() == 0
    # mirror_rows 对空批早返回, 不记 mirror 事件(没有动作就不该有流水)
    assert store.list_ledger(event="mirror") == []
    # parse 事件必须记; verdict 只跟 meta["success"] 走, 与「有没有行」无关
    parse_events = store.list_ledger(event="parse")
    assert parse_events[0]["verdict"] == "correct"
    # blocks 取自 meta(解析层说有 1 块), mirrored 取自实际落库行数(0 行):
    # 两者不等正是「那 1 块是 blank_page, 被 blocks_to_omni_rows 的 keep_types
    # 丢弃」的台账级证据 —— 空白页不落库这条不变量在这里被钉死。
    assert "blocks=1 mirrored=0" in parse_events[0]["detail"]
    assert "pg=0/disabled" in parse_events[0]["detail"]
    # 钉死 verdict 规则本身: success=False 才判 incorrect(fail-closed 的落点)
    store.store_document([], _meta("p1-empty-bad", success=False,
                                   doc_parse="FAILED_NO_TEXT", block_count=0))
    bad = store.list_ledger(parse_id="p1-empty-bad")
    assert bad[0]["verdict"] == "incorrect"


def test_write_pg_disabled_still_lets_store_succeed(docparse_home):
    """红线②: 落库降级必须「记下来」而不是让解析请求失败"""
    out = store.store_document(_blocks(), _meta("p1-pg-off"), write_pg_enabled=False)
    assert out["success"] is True
    assert out["pg"]["status"] == "disabled"
    assert store.knowledge_count() == 3
    assert store.list_parses(doc_parse="TEXT_LAYER")[0]["pg_status"] == "disabled"


# =============================================== C 组: PG 四态状态机
def test_pg_disabled_is_the_default_state_not_a_failure(docparse_home):
    cap = store.pg_capability()
    assert len(cap) == 9
    assert cap["state"] == store.PG_DISABLED
    assert cap["reason"] == f"{store._ENV_PG_DSN}_not_set"
    assert (cap["enabled"], cap["dsn_configured"], cap["writes_embeddings"]) == (False, False, False)
    assert cap["table"] == "omni.omni_knowledge"
    assert len(cap["columns"]) == 16


def test_pg_explicit_off_overrides_configured_dsn(docparse_home, monkeypatch):
    """显式关闭优先于 DSN 存在 —— 运维开关必须真能关掉写路径"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    monkeypatch.setenv(store._ENV_PG_ENABLED, "off")
    cap = store.pg_capability()
    assert cap["state"] == store.PG_DISABLED
    assert cap["dsn_configured"] is False
    assert store._pg_dsn() == ""


def test_pg_unavailable_when_dsn_set_but_driver_missing(docparse_home, monkeypatch):
    """disabled(没配) 与 unavailable(配了连不上) 必须可区分, 否则排障无方向"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    cap = store.pg_capability()
    if cap["driver_available"]:
        pytest.skip("本机存在 PG 驱动, unavailable 分支不可达")
    assert cap["state"] == store.PG_UNAVAILABLE
    assert cap["reason"] == "no_pg_driver"
    assert cap["driver"] == ""
    assert cap["dsn_configured"] is True


def test_write_pg_skip_ledgers_state_and_reason(docparse_home, monkeypatch):
    """skip 的 detail 恰为 `state:reason` —— 观测面按此串直接定位降级原因"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    rows = dps.blocks_to_omni_rows(_blocks())
    out = store.write_pg(rows)
    assert out == {"ok": False, "written": 0, "status": store.PG_UNAVAILABLE,
                   "error": "no_pg_driver"}
    skip = store.list_ledger(event="pg_skip")
    assert len(skip) == 1
    assert skip[0]["detail"] == f"{store.PG_UNAVAILABLE}:no_pg_driver"
    assert skip[0]["verdict"] == "unknown"  # 降级不是「不正确」, 是「没验成」


def test_write_pg_skips_even_with_empty_rows_when_not_ok(docparse_home):
    """state != ok 时先 skip 再谈 rows: 顺序反了就会漏记降级"""
    out = store.write_pg([])
    assert out["status"] == store.PG_DISABLED
    assert out["error"] == f"{store._ENV_PG_DSN}_not_set"
    assert len(store.list_ledger(event="pg_skip")) == 1


def test_write_pg_ok_path_binds_params_and_marks_rows_synced(docparse_home, monkeypatch):
    """OK 路径: 16 列占位符 + 值全走 params(硬规则⑤), 回写 pg_synced=1"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    sink = _fake_driver(monkeypatch)
    rows = _mirror()

    out = store.write_pg(rows)
    assert out == {"ok": True, "written": 3, "status": store.PG_OK, "error": ""}

    sql, params = sink[1]
    assert sql.startswith("INSERT INTO omni.omni_knowledge(")
    assert sql.count("%s") == 16
    assert "ON CONFLICT (id) DO UPDATE SET" in sql
    assert len(params) == 3
    assert all(len(p) == 16 for p in params)
    # risk_tags 传 Python list(psycopg 适配 TEXT[]), 不是 JSON 字符串
    assert isinstance(params[0][13], list)
    assert sink[0] == ("connect", [_FAKE_DSN])
    assert ("commit", []) in sink and ("close", []) in sink

    assert all(r["pg_synced"] is True for r in store.list_knowledge())
    pg_write = store.list_ledger(event="pg_write")
    assert pg_write[0]["detail"] == "pg_written=3"
    assert pg_write[0]["verdict"] == "correct"


def test_write_pg_error_is_ledgered_without_leaking_dsn(docparse_home, monkeypatch):
    """ERROR 路径: 只留异常类名与截断消息, 不外泄连接串(硬规则⑩)"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    _fake_driver(monkeypatch, boom=ConnectionError("boom"))
    rows = _mirror()

    out = store.write_pg(rows)
    assert out["ok"] is False
    assert out["status"] == store.PG_ERROR
    assert out["error"] == "ConnectionError: boom"
    assert _FAKE_DSN not in out["error"]

    err = store.list_ledger(event="error")
    assert err[0]["scope"] == "pg"
    assert err[0]["verdict"] == "incorrect"
    assert err[0]["detail"] == "pg_write_failed: ConnectionError: boom"
    assert _FAKE_DSN not in err[0]["detail"]

    # 镜像行必须被标脏, 否则「哪些行没同步成功」只能靠猜
    assert all(r["pg_synced"] is False for r in store.list_knowledge())
    assert all(r["pg_error"] == "ConnectionError: boom" for r in store.list_knowledge())


def test_pg_write_never_breaks_the_request(docparse_home, monkeypatch):
    """PG 整条路炸了, store_document 仍 success(本地镜像是主, PG 是副本)"""
    monkeypatch.setenv(store._ENV_PG_DSN, _FAKE_DSN)
    _fake_driver(monkeypatch, boom=RuntimeError("network unreachable"))
    out = store.store_document(_blocks(), _meta("p1-pg-boom"))
    assert out["success"] is True
    assert out["mirrored"] == 3
    assert out["pg"]["status"] == store.PG_ERROR
    assert store.list_parses(doc_parse="TEXT_LAYER")[0]["pg_status"] == store.PG_ERROR


# =============================================== D 组: 查询口径与台账
def test_list_knowledge_filters_and_content_truncation(docparse_home):
    _mirror("p1-query")
    long_row = dps.blocks_to_omni_rows(
        [dps.make_block(dps.BLOCK_TEXT, 9, "长" * 500, 0.95, source_id="contract_a")])
    store.mirror_rows(long_row, parse_id="p1-query")

    all_rows = store.list_knowledge()
    assert len(all_rows) == 4
    assert len(store.list_knowledge(source_type="document_table")) == 1
    assert len(store.list_knowledge(source_type="document_ocr")) == 1
    assert len(store.list_knowledge(source_id="contract_a")) == 4
    assert store.list_knowledge(source_id="nope") == []
    assert len(store.list_knowledge(min_page=2)) == 2
    assert len(store.list_knowledge(tenant_id="other")) == 0

    # with_content=False 截断正文: 观测面列表不该把整页文本灌进响应
    slim = store.list_knowledge(parse_id="p1-query", with_content=False)
    assert all(len(r["content_text"]) <= 120 for r in slim)
    assert max(len(r["content_text"]) for r in store.list_knowledge(parse_id="p1-query")) > 120
    # risk_tags 已从 JSON 串反序列化成 list, pg_synced 已 bool 化
    assert all(isinstance(r["risk_tags"], list) for r in slim)
    assert all(r["pg_synced"] is False for r in slim)


def test_knowledge_counts_shape_and_page_stats(docparse_home):
    _mirror("p1-counts")
    c = store.knowledge_counts()
    assert set(c) == {"total", "by_source_type", "by_modality", "distinct_sources",
                      "pg_synced", "pg_pending", "pages"}
    assert c["total"] == 3
    assert c["by_source_type"] == {"document": 1, "document_table": 1, "document_ocr": 1}
    assert c["by_modality"] == {"text": 3}
    assert c["distinct_sources"] == 1
    assert (c["pg_synced"], c["pg_pending"]) == (0, 3)
    assert set(c["pages"]) == {"min_page", "max_page", "distinct_pages"}
    assert (c["pages"]["min_page"], c["pages"]["max_page"]) == (1, 2)


def test_list_parses_meta_is_opt_in_but_get_parse_always_full(docparse_home):
    store.store_document(_blocks(), _meta("p1-list"))
    rows = store.list_parses()
    assert len(rows) == 1
    assert rows[0]["meta"] == {}          # 清单默认不带 meta(响应会显著变大)
    assert rows[0]["success"] is True
    assert rows[0]["truncated"] is False
    assert rows[0]["errors"] == []
    assert store.list_parses(with_meta=True)[0]["meta"]["parse_id"] == "p1-list"
    assert store.list_parses(doc_parse="PARSE_ERROR") == []
    assert store.list_parses(success=0) == []
    assert len(store.list_parses(success=1)) == 1
    # 详情恒带全量 meta: 排障时「这批为什么失败」必须一眼看到原文
    assert store.get_parse("p1-list")["meta"]["source_uri"] == "oss://docs/a.pdf"
    assert store.get_parse("nope") is None


def test_parse_stats_aggregates_states_and_failures(docparse_home):
    store.store_document(_blocks(), _meta("p1-ok"))
    store.store_document([], _meta("p1-bad", success=False, doc_parse="FAILED_NO_TEXT",
                                   block_count=0, table_count=0,
                                   errors=["no_text_extracted"]))
    s = store.parse_stats()
    assert set(s) == {"total_parses", "by_doc_parse", "by_ocr_engine", "totals",
                      "failures", "failure_count"}
    assert s["total_parses"] == 2
    assert s["by_doc_parse"] == {"TEXT_LAYER": 1, "FAILED_NO_TEXT": 1}
    assert s["by_ocr_engine"] == {}          # 空引擎不进分布(否则多出 '' 一档)
    assert s["failure_count"] == 1
    f = s["failures"][0]
    assert set(f) == {"parse_id", "source_id", "doc_parse", "errors", "stored_at"}
    assert f["parse_id"] == "p1-bad"
    assert f["errors"] == ["no_text_extracted"]
    assert s["totals"]["blocks"] == 4        # 失败那次 block_count=0
    assert s["totals"]["tables"] == 1


def test_record_parse_upsert_only_refreshes_counters(docparse_home):
    """同 parse_id 重记 = 补落库计数, 不是新增一条(台账按批次唯一)"""
    meta = _meta("p1-upsert")
    assert store.record_parse(meta, rows_mirrored=3, rows_pg=0)["recorded"] is True
    assert store.record_parse(meta, rows_mirrored=3, rows_pg=3,
                              pg_status=store.PG_OK)["recorded"] is True
    assert len(store.list_parses()) == 1
    row = store.list_parses(with_meta=True)[0]
    assert (row["rows_mirrored"], row["rows_pg"], row["pg_status"]) == (3, 3, "ok")
    assert row["page_count"] == 3            # 非计数列保持首次值
    assert len(store.list_ledger(event="parse")) == 2


def test_store_document_reports_converter_failure(docparse_home):
    """blocks_to_omni_rows 炸了要给出可定位的 error, 不能静默返回 0 行"""
    out = store.store_document([{"type": dps.BLOCK_TEXT, "page": "not-an-int",
                                 "content": "x", "confidence": 1.0}],
                               _meta("p1-conv-bad"))
    assert out["success"] is False
    assert out["mirrored"] == 0
    assert out["error"].startswith("blocks_to_omni_rows_failed: ")
    err = store.list_ledger(event="error")
    assert err[0]["scope"] == "store_document"
    assert err[0]["verdict"] == "incorrect"
    assert store.knowledge_count() == 0


def test_ledger_never_raises_even_when_db_is_broken(docparse_home, monkeypatch):
    """ledger 是错误处理器, 自己再抛就会用二次异常掩盖真实失败原因

    冒烟实测踩过: 表尚未建 → mirror 失败 → 转调 ledger 记账 → ledger 也
    "no such table" → 异常穿透到调用方。故此处钉死「永不抛」契约。
    """
    def _boom(params):
        raise sqlite3.OperationalError("no such table: store_ledger")

    monkeypatch.setattr(store, "_ledger_insert", _boom)
    assert store.ledger("error", "incorrect", scope="test", detail="x") is None


def test_status_reports_store_overview(docparse_home):
    st = store.status()
    assert len(st) == 10
    assert st["success"] is True
    assert set(st["tables"]) == {"omni_knowledge", "parse_ledger", "store_ledger"}
    assert st["env"]["home"] == str(docparse_home)
    assert st["env"]["dsn_key"] == store._ENV_PG_DSN
    assert st["pg"]["state"] == store.PG_DISABLED
    assert st["knowledge"]["total"] == 0
