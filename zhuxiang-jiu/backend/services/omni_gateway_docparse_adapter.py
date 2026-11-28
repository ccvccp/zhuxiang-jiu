"""omni_gateway Stage-2 适配层(用户裁定①: 不直接改 omni_gateway.py, 单独成文件)

被适配对象与形态约束
------------------------------------------------------------------
真宿主是 deploy/tmp/ubts4/omni_gateway.py —— 一个独立 FastAPI app, 不在
backend 包内, 也不能被 import(它 import 期就读 D:/ubts/config.json、建
psycopg 连接、写日志文件)。故本层**不做 import 期耦合**, 只提供:

    ① 与 gateway 逐符号同签名的替代实现(parse_document / build_prompt /
       response_confidence / _parse_meta / _EMPTY_PARSE / _PARSE_FAILED);
    ② verify_contract(module)  —— 不替换任何东西, 只核对 gateway 侧的契约
       有没有漂移(签名变了 / 常量改了 / async 掉了), 漂移即 incorrect;
    ③ install(module) / uninstall(module) —— 由**持有 gateway 模块对象的
       调用方**显式注入(测试用 types.ModuleType 桩; 生产由 gateway 进程内
       的一行 `adapter.install(sys.modules[__name__])` 完成)。

替换而非改写的理由: gateway 的 L1-L4 是"远程 ocr_service + VL 兜底"链路,
依赖 8095/18093 两个外部端点; 本仓 backend 侧零 PG 驱动、零远程 OCR, 那条链
在本机必然走到 L4。本层把 Stage-2 换成 **本地引擎链**(pytesseract+tesseract
→ winsdk Windows.Media.Ocr → 显式 ocr_error), 输出仍是 gateway 精确 8 键,
故 omni_chat / audit_log / inference_log 三处下游一行不改即可继续工作。

契约(必须与 omni_gateway.py 逐键一致, 漂移由 verify_contract 抓)
------------------------------------------------------------------
    parse_document → blocks / doc_parse / ocr_engine / ocr_pages /
                     ocr_conf_min / doc_conf_min / page_count / error
    _parse_meta    → doc_parse / ocr_engine / ocr_pages / ocr_conf_min /
                     parse_error / doc_block_count
    doc_parse 六值 → TEXT_LAYER / OCR_APPLIED / FAILED_NO_TEXT /
                     OCR_UNAVAILABLE / PARSE_ERROR / NO_DOCUMENT

fail-closed(安全硬规则强制项③): base64 解不开 / 解析抛异常 ⇒ doc_parse=
PARSE_ERROR + error 非空 + confidence 压到 <=0.2 + 回答带【本地降级模式】前缀,
绝不返回"看起来正常"的空 blocks。
"""

import asyncio
import base64
import binascii
import contextlib
import inspect
import logging
import time

import services.document_ensemble_service as ens
import services.document_parser_service as dps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 契约常量
# gateway omni_chat 消费的精确 8 键(顺序无关, 键名与缺省值有关)
PARSED_KEYS = (
    "blocks", "doc_parse", "ocr_engine", "ocr_pages",
    "ocr_conf_min", "doc_conf_min", "page_count", "error",
)
# gateway _parse_meta 写进审计 meta 的 6 键(红线③: doc_parse/ocr_engine 不许空)
META_KEYS = (
    "doc_parse", "ocr_engine", "ocr_pages", "ocr_conf_min",
    "parse_error", "doc_block_count",
)
# 失败档位(与 gateway._PARSE_FAILED 同值): confidence 封顶 0.2 + 回答加前缀
PARSE_FAILED = ("FAILED_NO_TEXT", "OCR_UNAVAILABLE", "PARSE_ERROR")

NO_DOCUMENT = "NO_DOCUMENT"
PARSE_ERROR = "PARSE_ERROR"

# gateway._EMPTY_PARSE 的镜像(omni_chat 在无 document 模态时用它)
EMPTY_PARSE = {
    "blocks": [], "doc_parse": NO_DOCUMENT, "ocr_engine": "none", "ocr_pages": 0,
    "ocr_conf_min": None, "doc_conf_min": None, "page_count": 0, "error": "",
}

# install() 会替换的符号; verify_contract() 会核对的符号 = 替换集 + 依赖集
REPLACED_SYMBOLS = (
    "parse_document", "build_prompt", "response_confidence",
    "_parse_meta", "_EMPTY_PARSE", "_PARSE_FAILED",
)
# 适配层不替换、但其存在与否决定"注入后链路是否还闭合"的上游符号
REQUIRED_SYMBOLS = ("route_modalities", "vector_search", "audit_log", "llm_stream")

BACKUP_ATTR = "_DOCPARSE_ADAPTER_BACKUP"
GATEWAY_MAX_PAGES = 50


# ---------------------------------------------------------------- Stage-2 替代实现
def _error_parsed(reason: str, *, page_count: int = 0) -> dict:
    """PARSE_ERROR 的统一出口: 8 键齐、error 非空、blocks 空"""
    return {
        "blocks": [], "doc_parse": PARSE_ERROR, "ocr_engine": "none", "ocr_pages": 0,
        "ocr_conf_min": None, "doc_conf_min": None, "page_count": page_count,
        "error": reason[:200],
    }


def _to_parsed(blocks: list, meta: dict) -> dict:
    """dps 的 (blocks, meta) → gateway 的 8 键

    键差修补(这是本适配层存在的核心理由):
      gateway 要 ocr_conf_min 与 doc_conf_min 两个分开的置信度, dps.meta 只有
      一个 confidence_min。ocr_conf_min 只从 type=ocr_text 的块取 min —— 混用
      会把文字层块的 0.95 掺进去, 扫描件"OCR 质量差"这个信号就被冲淡了,
      而它恰恰是 L4 降级判定的依据。doc_conf_min 直接用 meta.confidence_min。
    """
    return {
        "blocks": blocks,
        "doc_parse": meta.get("doc_parse") or NO_DOCUMENT,
        "ocr_engine": meta.get("ocr_engine") or "none",
        "ocr_pages": int(meta.get("ocr_pages") or 0),
        "ocr_conf_min": ens.ocr_conf_min(blocks),
        "doc_conf_min": meta.get("confidence_min"),
        "page_count": int(meta.get("page_count") or 0),
        "error": "; ".join(meta.get("errors") or []),
    }


async def parse_document(b64: str, max_pages: int = GATEWAY_MAX_PAGES,
                         scene: str = "generic", *, request_id: str = "",
                         tenant_id: str = "default") -> dict:
    """gateway Stage-2 的本地引擎替代实现(async, 8 键返回, 永不抛异常)

    与 gateway 原实现的三点差异, 每一点都是刻意的:
      ① 不走远程 ocr_service/VL, 走 dps 的本地四级降级链(本机无外部端点);
      ② 阻塞解析放 asyncio.to_thread, 不卡事件循环(gateway 原版同理用 run_in_executor);
      ③ 解析失败返回 PARSE_ERROR 而不是 raise —— gateway 原版是 raise HTTPException(502),
         那会让审计里丢掉 doc_parse 档位(红线②③)。本层保证"失败也有可审计的档位"。
    """
    t0 = time.perf_counter()
    if not isinstance(b64, str) or not b64.strip():
        return _error_parsed("empty_b64")
    try:
        raw = base64.b64decode(b64, validate=False)
    except (binascii.Error, ValueError) as e:
        return _error_parsed(f"b64_decode_failed: {e}")
    if not raw:
        return _error_parsed("empty_bytes_after_decode")
    try:
        blocks, meta = await asyncio.to_thread(
            dps.parse_document_for_gateway, raw,
            request_id=request_id, tenant_id=tenant_id,
            max_pages=max_pages, scene=scene,
        )
    except Exception as e:
        logger.warning("docparse adapter parse failed: %s", e)
        return _error_parsed(f"{e.__class__.__name__}: {e}")
    out = _to_parsed(blocks, meta)
    logger.info("docparse adapter parse_id=%s doc_parse=%s ocr_engine=%s pages=%s "
                "blocks=%d elapsed=%dms", meta.get("parse_id", ""), out["doc_parse"],
                out["ocr_engine"], out["page_count"], len(blocks),
                int((time.perf_counter() - t0) * 1000))
    return out


def build_prompt(query: str, evidence: list, doc_blocks: list) -> str:
    """gateway build_prompt 的替代实现(同签名同三段骨架)

    表格块改走 dps 的 `[表格 NxM] <html>` 渲染: gateway 原版对每个块统一
    `content[:400]`, 表格块的 content 是 JSON 行数组, 截断即残缺 JSON。
    """
    return ens.compose_prompt(query or "", evidence, doc_blocks or [])


def _parse_meta(parsed: dict) -> dict:
    """gateway._parse_meta 的镜像(6 键, 红线③: 空值兜底为 NO_DOCUMENT/none)"""
    p = parsed or {}
    return {
        "doc_parse": p.get("doc_parse") or NO_DOCUMENT,
        "ocr_engine": p.get("ocr_engine") or "none",
        "ocr_pages": p.get("ocr_pages") or 0,
        "ocr_conf_min": p.get("ocr_conf_min"),
        "parse_error": p.get("error") or "",
        "doc_block_count": len(p.get("blocks") or []),
    }


def response_confidence(evidence: list, parsed: dict) -> float:
    """gateway.response_confidence 的镜像(同公式, 便于 A/B 对齐)

    base = min(0.99, 0.5 + 0.1*len(evidence));
    doc_conf_min 为数值时压到 0.35+0.6*conf; 失败档再封顶 0.2。
    """
    base = min(0.99, 0.5 + 0.1 * len(evidence or []))
    conf = (parsed or {}).get("doc_conf_min")
    if conf is not None:
        # 非数值 conf(空串/脏字段)不压 base: 压分只在 conf 真能转成 float 时发生,
        # 否则宁可保留 base 也不谎报一个低分(与 gateway.response_confidence 同口径)。
        with contextlib.suppress(TypeError, ValueError):
            base = min(base, round(0.35 + 0.6 * float(conf), 2))
    if (parsed or {}).get("doc_parse") in PARSE_FAILED:
        base = min(base, 0.2)
    return round(base, 4)


def degrade_prefix(parsed: dict) -> str:
    """L4 前缀(与 gateway 同文案): 失败档必须让调用方在**回答正文**里看见降级"""
    return ens.degrade_prefix({
        "doc_parse": (parsed or {}).get("doc_parse") or NO_DOCUMENT,
        "error": (parsed or {}).get("error") or "",
    })


# ---------------------------------------------------------------- 契约核对与注入
def _arity(fn) -> int:
    """位置参数个数(排除 kw-only 与 *args/**kwargs), 用于签名漂移检测"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return -1
    return sum(1 for p in sig.parameters.values()
               if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))


def _check_symbol(module, name: str) -> list[str]:
    """单符号漂移项(空列表 = 无漂移)"""
    out: list[str] = []
    if not hasattr(module, name):
        return [f"missing:{name}"]
    obj = getattr(module, name)
    if name == "parse_document":
        if not asyncio.iscoroutinefunction(obj):
            out.append("parse_document_not_async")
        n = _arity(obj)
        if n not in (1, 2, 3):
            out.append(f"parse_document_arity={n}")
    elif name == "build_prompt":
        if _arity(obj) != 3:
            out.append(f"build_prompt_arity={_arity(obj)}")
    elif name == "response_confidence":
        if _arity(obj) != 2:
            out.append(f"response_confidence_arity={_arity(obj)}")
    elif name == "_parse_meta":
        if _arity(obj) != 1:
            out.append(f"_parse_meta_arity={_arity(obj)}")
    elif name == "_EMPTY_PARSE":
        if not isinstance(obj, dict):
            out.append("_EMPTY_PARSE_not_dict")
        else:
            missing = sorted(set(PARSED_KEYS) - set(obj))
            extra = sorted(set(obj) - set(PARSED_KEYS))
            if missing:
                out.append(f"_EMPTY_PARSE_missing={','.join(missing)}")
            if extra:
                out.append(f"_EMPTY_PARSE_extra={','.join(extra)}")
    elif name == "_PARSE_FAILED":
        if tuple(obj) != PARSE_FAILED:
            out.append(f"_PARSE_FAILED={tuple(obj)!r}")
    return out


def verify_contract(module) -> dict:
    """核对 gateway 侧契约是否与本适配层一致(只读, 不改任何东西)

    verdict 口径与 store 台账同语义: 符号齐全且零漂移 ⇒ correct;
    有缺失/漂移 ⇒ incorrect; module 为 None 或不可内省 ⇒ unknown(fail-closed)。
    """
    if module is None:
        return {"ok": False, "verdict": "unknown", "checked": 0,
                "missing": [], "drift": [], "detail": "module_is_none"}
    names = REPLACED_SYMBOLS + REQUIRED_SYMBOLS
    missing: list[str] = []
    drift: list[str] = []
    for name in names:
        items = _check_symbol(module, name)
        for it in items:
            (missing if it.startswith("missing:") else drift).append(it)
    ok = not missing and not drift
    return {
        "ok": ok,
        "verdict": "correct" if ok else "incorrect",
        "checked": len(names),
        "missing": missing,
        "drift": drift,
        "detail": "" if ok else "; ".join(missing + drift)[:300],
        "module": getattr(module, "__name__", "?"),
    }


def _backup(module) -> dict:
    return getattr(module, BACKUP_ATTR, None) or {}


def install(module) -> dict:
    """把替代实现注入 gateway 模块对象(原件备份到模块自身的 BACKUP_ATTR)

    先 verify_contract 再注入: 契约已漂移时**拒绝注入**(fail-closed) —— 在
    签名对不上的宿主上替换函数, 只会把"明显的 AttributeError"换成"安静的
    错误结果"。备份挂在 module 上而不是本模块的全局 dict, 这样同时给多个
    模块(测试桩 + 真 gateway)注入也不会互相覆盖。
    """
    report: dict = {"ok": False, "verdict": "unknown", "installed": [], "skipped": [],
                    "contract": verify_contract(module)}
    if not report["contract"]["ok"]:
        report["detail"] = "contract_drift_refuse_install"
        return report
    backup = dict(_backup(module))
    replacements = {
        "parse_document": parse_document,
        "build_prompt": build_prompt,
        "response_confidence": response_confidence,
        "_parse_meta": _parse_meta,
        "_EMPTY_PARSE": dict(EMPTY_PARSE),
        "_PARSE_FAILED": tuple(PARSE_FAILED),
    }
    for name, obj in replacements.items():
        if name not in backup and hasattr(module, name):
            backup[name] = getattr(module, name)
        setattr(module, name, obj)
        report["installed"].append(name)
    setattr(module, BACKUP_ATTR, backup)
    report.update(ok=True, verdict="correct",
                  detail=f"installed={len(report['installed'])}")
    logger.info("docparse adapter installed into %s: %s",
                getattr(module, "__name__", "?"), ",".join(report["installed"]))
    return report


def uninstall(module) -> dict:
    """还原 install() 之前的符号(无备份的符号保持适配层实现, 不动)"""
    backup = _backup(module)
    restored: list[str] = []
    for name, obj in backup.items():
        setattr(module, name, obj)
        restored.append(name)
    if hasattr(module, BACKUP_ATTR):
        delattr(module, BACKUP_ATTR)
    logger.info("docparse adapter uninstalled from %s: %s",
                getattr(module, "__name__", "?"), ",".join(restored) or "-")
    return {"ok": True, "restored": restored,
            "verdict": "correct" if backup else "unknown"}


def capability() -> dict:
    """适配层自述: 本地引擎能力 + 契约常量(观测面/ demo 脚本回显用)"""
    cap = dps.capability()
    cap.update({
        "adapter": "omni_gateway_docparse_adapter",
        "contract": {"parsed_keys": list(PARSED_KEYS), "meta_keys": list(META_KEYS),
                     "parse_failed": list(PARSE_FAILED), "empty_parse": dict(EMPTY_PARSE)},
        "replaced_symbols": list(REPLACED_SYMBOLS),
        "required_symbols": list(REQUIRED_SYMBOLS),
        "gateway_max_pages": GATEWAY_MAX_PAGES,
    })
    return cap
