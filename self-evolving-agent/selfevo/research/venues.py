"""投稿 venue 配置：页数、匿名、模板与摘要限制。

这里是“可独立投稿”的最后一层：同一份论文包可以按目标 venue 重新排版/检查，
而不是把“通用 article”当成所有会议的格式。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class VenueProfile:
    key: str
    name: str
    page_limit_total: int
    page_limit_content: int
    anonymous: bool
    template: str
    abstract_max_words: int
    requires_latex: bool
    notes: str

    def to_dict(self) -> dict:
        return asdict(self)


VENUES: dict[str, VenueProfile] = {
    "generic": VenueProfile(
        key="generic",
        name="Generic Conference (double-blind)",
        page_limit_total=9,
        page_limit_content=8,
        anonymous=True,
        template="article/ctex",
        abstract_max_words=400,
        requires_latex=False,
        notes="通用 8 页正文 + 参考文献；用于内部评审或预印本。",
    ),
    "neurips": VenueProfile(
        key="neurips",
        name="NeurIPS-style (double-blind)",
        page_limit_total=9,
        page_limit_content=8,
        anonymous=True,
        template="neurips-like",
        abstract_max_words=300,
        requires_latex=True,
        notes="8 页正文 + 无限参考文献；正式投稿需替换官方 neurips_2024.sty。",
    ),
    "iclr": VenueProfile(
        key="iclr",
        name="ICLR-style (double-blind)",
        page_limit_total=10,
        page_limit_content=9,
        anonymous=True,
        template="iclr-like",
        abstract_max_words=300,
        requires_latex=True,
        notes="9 页正文 + 参考文献；正式投稿需替换官方 iclr2025_conference.sty。",
    ),
    "acl": VenueProfile(
        key="acl",
        name="ACL-style (double-blind)",
        page_limit_total=9,
        page_limit_content=8,
        anonymous=True,
        template="acl-like",
        abstract_max_words=250,
        requires_latex=True,
        notes="8 页正文（含参考文献的 venue 需再压缩）；正式投稿需 ACL 模板。",
    ),
    "chinese_journal": VenueProfile(
        key="chinese_journal",
        name="中文期刊（署名）",
        page_limit_total=12,
        page_limit_content=10,
        anonymous=False,
        template="chinese-journal-docx",
        abstract_max_words=400,
        requires_latex=False,
        notes="中文期刊通常接受 DOCX/PDF；需补充作者、基金与通信作者信息。",
    ),
}


def get_venue(key: str) -> VenueProfile:
    if key not in VENUES:
        raise KeyError(f"未知 venue: {key}; 可选: {', '.join(VENUES)}")
    return VENUES[key]
