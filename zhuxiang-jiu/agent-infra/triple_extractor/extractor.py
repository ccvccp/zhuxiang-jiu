"""三元组自动抽取器(规则引擎 + LLM 双模式)——进化知识库的自动进料口

# [进化 2026-10-19] 源自 Agent 基建方案文档"LLM 三元组自动抽取"(P2 末项):
# 当前 evolution_log.json 为人工提炼, 本模块实现"变更文本 -> 候选三元组"。

双模式架构(强制 fallback 链):
    1. 规则引擎(默认, 零依赖零成本): 谓词触发词表 + 实体词典(知识库实体
       与别名最长匹配归一化) + 同(s,p,o)去重保留最新最高置信
    2. LLM 增强(可选, OpenAI 兼容协议): 环境变量注入(与 backend 小竹
       同款 XIAOZHU_LLM_BASE_URL 约定), 输出经 Pydantic 校验, 坏输出
       自动降级回规则引擎(schema-mirror + error-handling 约束)

候选不直接写库: 输出 TripleCandidate 列表供人工确认后合并(进化感知:
Agent 记录需可审计, 盲写污染知识库)。
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel, Field, field_validator

from knowledge_query import VALID_PREDICATES, EvolutionKnowledgeBase

# ---------------- 候选模型(schema-mirror: BaseModel + dataclass 镜像) ----------------

class TripleCandidate(BaseModel):
    """LLM/规则抽取的候选三元组(入库前需人工确认)"""
    subject: str = Field(..., min_length=2, max_length=64)
    predicate: str
    object: str = Field(..., min_length=2, max_length=64)
    confidence: float = Field(0.7, ge=0.0, le=1.0)
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    source_ref: str = ""

    @field_validator("predicate")
    @classmethod
    def _pred_enum(cls, v: str) -> str:
        if v not in VALID_PREDICATES:
            raise ValueError(f"predicate 必须是 {sorted(VALID_PREDICATES)} 之一, 得到 {v!r}")
        return v


@dataclass
class ExtractResult:
    """Result 契约: ok=True 携带候选, ok=False 携带可定位错误"""
    ok: bool
    candidates: list[TripleCandidate] = field(default_factory=list)
    error: str | None = None
    mode: str = "rules"  # rules | llm | llm->rules(fallback)


# ---------------- 谓词触发词表(规则引擎核心) ----------------

PREDICATE_TRIGGERS: list[tuple[str, tuple[str, ...]]] = [
    ("rootCause",     ("根因", "因为", "由于", "root cause", "rootcause")),
    ("fixApplied",    ("修复", "解决", "改正", "fix", "resolved")),
    ("hasDefect",     ("缺陷", "bug", "事故", "报错", "失败", "异常", "驳回")),
    ("replacedBy",    ("替换", "改为", "更换", "replaced", "switch to")),
    ("introducedRule", ("新增规则", "规范", "必须", "禁止", "铁律", "门禁")),
    ("deprecatedIn",  ("弃用", "废弃", "下线", "deprecated")),
    ("resolvedBy",    ("闭环", "根治", "彻底解决")),
]


class LLMClient(Protocol):
    """可注入的 LLM 客户端(测试 mock 与真实实现共用协议)"""
    def complete(self, system: str, user: str) -> str: ...


class EnvLLMClient:
    """OpenAI 兼容协议客户端(env 注入, 与 backend 小竹共用配置约定)"""

    def __init__(self) -> None:
        self.base_url = (os.environ.get("LLM_TRIPLE_BASE_URL")
                         or os.environ.get("XIAOZHU_LLM_BASE_URL", "")).rstrip("/")
        self.api_key = (os.environ.get("LLM_TRIPLE_API_KEY")
                        or os.environ.get("XIAOZHU_LLM_API_KEY")
                        or os.environ.get("DASHSCOPE_API_KEY", ""))
        self.model = (os.environ.get("LLM_TRIPLE_MODEL")
                      or os.environ.get("LLM_MODEL_PROMO", "qwen-plus"))

    @property
    def available(self) -> bool:
        return bool(self.base_url and self.api_key)

    def complete(self, system: str, user: str) -> str:
        payload = json.dumps({"model": self.model, "temperature": 0,
                              "messages": [{"role": "system", "content": system},
                                           {"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


SYSTEM_PROMPT = """你是竹香酒项目的知识抽取器。从变更文本中抽取三元组, 仅输出 JSON 数组:
[{"subject":"实体ID(英文snake_case)","predicate":"hasDefect|rootCause|fixApplied|resolvedBy|deprecatedIn|replacedBy|introducedRule","object":"实体ID或简短事实(<=64字符)","confidence":0.0-1.0}]
规则: 只抽取确凿事实; 无可抽取内容输出 []; 禁止输出 JSON 以外任何文字。"""


class TripleExtractor:
    """双模式抽取器: 优先 LLM(可用时), 坏输出/不可用降级规则引擎"""

    def __init__(self, kb: EvolutionKnowledgeBase | None = None,
                 llm: LLMClient | None = None) -> None:
        # [进化 2026-10-19] fail-soft: 知识库文件缺失/损坏时降级空词典
        # (ECS 联调实锤 kb=None 崩溃)——LLM 模式不依赖词典, 规则模式自然零候选
        if kb is not None:
            self.kb = kb
        else:
            try:
                self.kb = EvolutionKnowledgeBase.load()
            except Exception:
                self.kb = EvolutionKnowledgeBase([], {})
        self._llm = llm
        # 实体词典: 规范ID + 全部别名 -> ID(最长优先匹配)
        dict_: dict[str, str] = {}
        # [进化 2026-10-19] 词典源改用 self.kb: 原代码误用局部参数 kb,
        # kb=None(不传参)时崩溃——本地测试全传 kb 未暴露, ECS 联调实锤
        _kb = self.kb
        for canonical in {t.subject for t in _kb._triples} | \
                          {t.object for t in _kb._triples if len(t.object) > 3}:
            dict_[canonical] = canonical
        for alias, canonical in self.kb._aliases.items():
            dict_[alias] = canonical
        self._entity_dict = dict(sorted(dict_.items(), key=lambda kv: -len(kv[0])))

    # ---------- 实体归一化 ----------
    def _match_entities(self, text: str) -> list[str]:
        found: list[str] = []
        for name, canonical in self._entity_dict.items():
            if name in text and canonical not in found:
                found.append(canonical)
        return found

    # ---------- 规则引擎 ----------
    def extract_rules(self, text: str, timestamp: str = "",
                      source_ref: str = "") -> list[TripleCandidate]:
        out: list[TripleCandidate] = []
        ts = timestamp or datetime.now().isoformat(timespec="seconds")
        ents = self._match_entities(text)
        for predicate, triggers in PREDICATE_TRIGGERS:
            if any(t.lower() in text.lower() for t in triggers):
                # 宾语: 第二实体或谓词后的短名词短语(<=12字)
                for subj in ents[:2]:
                    obj = next((e for e in ents if e != subj), None)
                    if obj is None:
                        m = re.search(r"(?:修复|解决|改为|替换|新增规则)[了:]?\s*([\w\u4e00-\u9fff%-]{2,12})", text)
                        obj = m.group(1) if m else "unspecified"
                    out.append(TripleCandidate(
                        subject=subj, predicate=predicate, object=obj,
                        confidence=0.6, timestamp=ts, source_ref=source_ref or text[:40]))
        return dedupe(out)

    # ---------- LLM 模式 ----------
    def extract_llm(self, text: str, timestamp: str = "",
                    source_ref: str = "") -> ExtractResult:
        assert self._llm is not None
        # [进化 2026-10-19] complete 本身纳入降级: ECS 联调实锤 glm-5.3
        # 偶发 30s 读超时直接崩溃——LLM 不可用(含网络层)必须降级规则引擎
        try:
            raw = self._llm.complete(SYSTEM_PROMPT, text[:2000])
        except Exception as e:
            fb = self.extract_rules(text, timestamp, source_ref)
            return ExtractResult(ok=True, candidates=fb,
                                 error=f"LLM 调用失败({type(e).__name__}), 已降级规则引擎",
                                 mode="llm->rules")
        try:
            data = json.loads(_strip_code_fence(raw))
            if not isinstance(data, list):
                raise ValueError("顶层必须是数组")
            now = datetime.now().isoformat(timespec="seconds")
            cands = []
            for item in data:
                kwargs = dict(item)
                kwargs.setdefault("timestamp", timestamp or now)
                kwargs.setdefault("source_ref", source_ref or text[:40])
                cands.append(TripleCandidate(**kwargs))
            return ExtractResult(ok=True, candidates=dedupe(cands), mode="llm")
        except Exception as e:
            # 坏输出降级规则引擎(error-handling: 不中断, 记录原因)
            fb = self.extract_rules(text, timestamp, source_ref)
            return ExtractResult(ok=True, candidates=fb,
                                 error=f"LLM 输出校验失败({e}), 已降级规则引擎",
                                 mode="llm->rules")

    # ---------- 统一入口 ----------
    def extract(self, text: str, timestamp: str = "",
                source_ref: str = "") -> ExtractResult:
        if self._llm is not None:
            return self.extract_llm(text, timestamp, source_ref)
        env_client = EnvLLMClient()
        if env_client.available:
            self._llm = env_client
            return self.extract_llm(text, timestamp, source_ref)
        return ExtractResult(ok=True, candidates=self.extract_rules(text, timestamp, source_ref))


def dedupe(cands: list[TripleCandidate]) -> list[TripleCandidate]:
    """同(subject, predicate, object): 保留 confidence 最高且 timestamp 最新"""
    best: dict[tuple[str, str, str], TripleCandidate] = {}
    for c in cands:
        key = (c.subject, c.predicate, c.object)
        cur = best.get(key)
        if cur is None or (c.confidence, c.timestamp) > (cur.confidence, cur.timestamp):
            best[key] = c
    return list(best.values())


def _strip_code_fence(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    return raw
