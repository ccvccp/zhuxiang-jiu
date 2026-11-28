# -*- coding: utf-8 -*-
"""第 57 章 ``GET /v1/arch/query`` 的确定性文档检索。

纪律:
- 纯本地、纯正则/计数打分, 不调模型, 因此不扣 Token 配额;
- 语料根未配置或不存在时由 server 直接回 503, 本模块只负责"给了根就能查";
- 只读 .md / .txt, 跳过隐藏目录与超大文件, 防止误扫二进制与挂载盘炸内存;
- 任何一个文件读不出来就跳过该文件, 不让单文件损坏拖垮整个问答。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# 只认这两类纯文本语料; 方案文档(.md) 与导出文本(.txt)
SUFFIXES: tuple[str, ...] = (".md", ".txt")
MAX_FILE_BYTES = 1_048_576
MAX_FILES = 2_000
CHUNK_CHARS = 600
SNIPPET_CHARS = 240
# 文件名命中比正文命中更可信, 给 3 倍权重
NAME_WEIGHT = 3

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_PARAGRAPH_RE = re.compile(r"\n\s*\n+")


def _terms(text: str) -> list[str]:
    """问题分词: 英文/数字按词, 中文按二元组(避免引入分词库)。"""
    lowered = text.lower()
    words = _WORD_RE.findall(lowered)
    grams: list[str] = []
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            grams.append(run)
            continue
        grams.extend(run[i : i + 2] for i in range(len(run) - 1))
    return words + grams


@dataclass(frozen=True)
class Chunk:
    """一个可检索的正文块, 保留来源相对路径。"""

    path: str
    text: str


class ArchIndex:
    """把文档根下所有纯文本切成块, 用词频打分做确定性检索。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ValueError(f"文档根不存在: {self.root}")

    # ------------------------------------------------------------ 扫描
    def _files(self) -> list[Path]:
        found: list[Path] = []
        for path in sorted(self.root.rglob("*")):
            if len(found) >= MAX_FILES:
                break
            if not path.is_file():
                continue
            if path.suffix.lower() not in SUFFIXES:
                continue
            # 跳过隐藏目录/隐藏文件(.git / .trae 等)
            if any(part.startswith(".") for part in path.relative_to(self.root).parts):
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            found.append(path)
        return found

    def _chunks(self, path: Path) -> list[Chunk]:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return []
        rel = path.relative_to(self.root).as_posix()
        out: list[Chunk] = []
        for para in _PARAGRAPH_RE.split(text):
            body = para.strip()
            if not body:
                continue
            # 超长段落按 CHUNK_CHARS 硬切, 保证每个块都能整段返回
            for start in range(0, len(body), CHUNK_CHARS):
                piece = body[start : start + CHUNK_CHARS].strip()
                if piece:
                    out.append(Chunk(path=rel, text=piece))
        return out

    # ------------------------------------------------------------ 检索
    def query(self, question: str, *, path: str | None = None, limit: int = 3) -> dict[str, object]:
        """按问题打分返回 top-N 片段; 无命中时 answer 为空串而不是编造。"""
        text = (question or "").strip()
        if not text:
            raise ValueError("question 不能为空")
        terms = _terms(text)
        if not terms:
            raise ValueError("question 中没有可检索的词")
        limit = max(1, min(int(limit or 3), 10))

        candidates: list[Path] = []
        for item in self._files():
            if path and not item.relative_to(self.root).as_posix().startswith(path):
                continue
            candidates.append(item)

        scored: list[tuple[float, Chunk]] = []
        for item in candidates:
            rel = item.relative_to(self.root).as_posix().lower()
            name_bonus = NAME_WEIGHT * sum(1 for term in terms if term in rel)
            for chunk in self._chunks(item):
                lowered = chunk.text.lower()
                hits = sum(lowered.count(term) for term in terms)
                if not hits and not name_bonus:
                    continue
                scored.append((float(hits) + float(name_bonus), chunk))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:limit]
        refs = [
            {
                "path": chunk.path,
                "score": round(score, 3),
                "snippet": chunk.text[:SNIPPET_CHARS],
            }
            for score, chunk in top
        ]
        answer = "\n\n".join(chunk.text for _, chunk in top[:2]).strip()
        return {"answer": answer, "refs": refs, "terms": terms[:20], "hits": len(scored)}
