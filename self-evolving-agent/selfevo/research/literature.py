"""文献调研：本地语料、BM25 检索、缺口抽取与综述生成。

本模块刻意不依赖外部检索服务，保证离线可复现；`LiteratureCorpus` 可替换为
接入真实数据库的 Provider。中文按字符 bigram 切分，英文按词切分。
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from selfevo.research.models import Gap, LiteratureHit, LiteratureNote

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-zA-Z0-9_]+")
_STOP = {
    "的", "了", "与", "和", "在", "是", "为", "对", "从", "到", "及", "或",
    "the", "a", "an", "of", "and", "to", "in", "for", "on", "with", "is", "are",
}


def tokenize(text: str) -> list[str]:
    text = text.lower()
    tokens: list[str] = []
    for word in _WORD.findall(text):
        if word not in _STOP and len(word) > 1:
            tokens.append(word)
    for run in _CJK.findall(text):
        chars = [c for c in run if c not in _STOP]
        tokens.extend(chars)
        tokens.extend(chars[i] + chars[i + 1] for i in range(len(chars) - 1))
    return tokens


class LiteratureCorpus:
    def __init__(self, notes: list[LiteratureNote]) -> None:
        self.notes = notes
        self._docs = [tokenize(self._searchable(note)) for note in notes]
        self._df: Counter[str] = Counter()
        for doc in self._docs:
            self._df.update(set(doc))
        self._avgdl = sum(len(d) for d in self._docs) / max(len(self._docs), 1)
        self._n = len(self._docs)

    @staticmethod
    def _searchable(note: LiteratureNote) -> str:
        return " ".join(
            [note.title, note.abstract, " ".join(note.key_points), " ".join(note.gaps), " ".join(note.tags)]
        )

    @classmethod
    def load(cls, path: str | Path) -> "LiteratureCorpus":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls([LiteratureNote(**item) for item in payload])

    # ------------------------------------------------------------------ #
    def search(self, query: str, top_k: int = 5) -> list[LiteratureHit]:
        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        hits: list[LiteratureHit] = []
        k1, b = 1.5, 0.75
        for note, doc in zip(self.notes, self._docs):
            if not doc:
                continue
            tf = Counter(doc)
            dl = len(doc)
            score = 0.0
            matched = []
            for term in set(q_tokens):
                if term not in tf:
                    continue
                df = self._df.get(term, 0)
                idf = math.log(1.0 + (self._n - df + 0.5) / (df + 0.5))
                denom = tf[term] + k1 * (1.0 - b + b * dl / max(self._avgdl, 1e-9))
                score += idf * tf[term] * (k1 + 1.0) / denom
                matched.append(term)
            if score > 0:
                hits.append(LiteratureHit(note, float(score), sorted(set(matched))))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:top_k]

    def gaps(self, query: str, hits: list[LiteratureHit] | None = None, top_k: int = 5) -> list[Gap]:
        hits = hits or self.search(query, top_k=5)
        q_tokens = set(tokenize(query))
        candidates: dict[str, Gap] = {}
        for rank, hit in enumerate(hits):
            for idx, text in enumerate(hit.note.gaps):
                overlap = len(q_tokens & set(tokenize(text))) / max(len(q_tokens), 1)
                score = 0.6 * overlap + 0.4 / (rank + 1)
                gap_id = f"{hit.note.id}-g{idx + 1}"
                candidates[gap_id] = Gap(
                    id=gap_id,
                    description=text,
                    evidence_ids=[hit.note.id],
                    score=round(score, 4),
                    severity=0.5,
                )
        ordered = sorted(candidates.values(), key=lambda g: g.score, reverse=True)
        return ordered[:top_k]

    # ------------------------------------------------------------------ #
    def render_survey(
        self, theme: str, hits: list[LiteratureHit], gaps: list[Gap], *, focus: str | None = None
    ) -> str:
        lines = [f"# 文献调研：{theme}", ""]
        lines.append(f"本地语料共 {len(self.notes)} 条；围绕主题检索到 {len(hits)} 条相关文献。")
        lines.append("")
        if focus:
            lines.append(f"本轮检索焦点：{focus}")
            lines.append("")
        lines.append("## 检索结果")
        lines.append("")
        lines.append("| # | 文献 | 年份 | 相关度 | 关键点 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for i, hit in enumerate(hits, start=1):
            note = hit.note
            key = "；".join(note.key_points[:2])
            lines.append(f"| [{i}] | {note.title} | {note.year} | {hit.score:.2f} | {key} |")
        lines.append("")
        lines.append("## 研究缺口")
        lines.append("")
        for gap in gaps:
            evidence = ", ".join(f"[{_cite_index(hits, eid)}]" for eid in gap.evidence_ids)
            lines.append(f"- **{gap.id}**（score={gap.score:.2f}，证据 {evidence}）：{gap.description}")
        lines.append("")
        lines.append("## 综述")
        lines.append("")
        tags = Counter(tag for hit in hits for tag in hit.note.tags)
        common = "、".join(tag for tag, _ in tags.most_common(5)) or "自进化 Agent"
        lines.append(
            f"检索结果显示，现有工作集中在 {common} 等方向。"
            f"其中 {hits[0].note.title}（{hits[0].note.year}）提供了最相关的证据。"
            if hits
            else "本地语料未检索到直接相关条目。"
        )
        if gaps:
            lines.append(
                "综合来看，最值得推进的缺口是："
                + "；".join(gap.description for gap in gaps[:3])
                + "。这些缺口将作为本轮假设生成的输入。"
            )
        lines.append("")
        lines.append("## 参考文献（本轮检索）")
        lines.append("")
        for i, hit in enumerate(hits, start=1):
            lines.append(f"[{i}] {hit.note.citation()}")
        lines.append("")
        return "\n".join(lines)


def _cite_index(hits: list[LiteratureHit], note_id: str) -> int:
    for i, hit in enumerate(hits, start=1):
        if hit.note.id == note_id:
            return i
    return 1


def survey_bundle(
    corpus: LiteratureCorpus, theme: str, focus: str | None = None
) -> tuple[list[LiteratureHit], list[Gap], str]:
    """检索文献、抽取缺口并渲染综述。

    `focus` 为 None 时与只传 theme 完全等价；传入 focus 时用 `theme + focus`
    扩展检索式，使后续轮次的文献调研随研究进展真正重检索，而不是每轮产出
    逐字相同的综述。
    """
    query = f"{theme} {focus}".strip() if focus else theme
    hits = corpus.search(query, top_k=7)
    gaps = corpus.gaps(query, hits)
    return hits, gaps, corpus.render_survey(theme, hits, gaps, focus=focus)
