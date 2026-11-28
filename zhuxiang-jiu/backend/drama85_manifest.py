"""85号·快照 raw_json 溯源段(C3, docs/短剧榜单采集持久化落地方案.md)

三个写入口的 raw_json 口径各自分叉:
  persist_worker : {"contract": 原样契约}
  xinbang        : {条目全字段挑非 None}
  media          : {"board": …, "ctx": …}
⇒ 回看一条快照时无法判定它出自哪个 source、哪套解析器、哪次抓取、覆盖哪个周期,
  只能靠 raw_url 反推, 而 raw_url 会被后续同址抓取覆盖。

本模块是这三处的**单一真值源**(C3 的全部价值就在口径统一, helper 必须只有一份;
各 crawler 自行复制会重演分叉)。

★ 只**追加**顶层 "manifest" 键, 不动任何既有键, 也不重构顶层形状 ——
  raw_json.contract.contentType / raw_json.ctx / raw_json.board /
  raw_json.{season,episodes,genre,detail} 已被多份文档当作可回溯口径引用
  (docs/P0周期验证复盘报告模板.md、docs/批3新剧与既有榜单匹配分析.md、
  docs/DataEye月度榜单对比报告.md、更新日志.md 多处)。
"""
from __future__ import annotations

from datetime import datetime

# 溯源段形状版本: manifest 字段集若增删则 +1, 便于离线批处理按版本分流。
MANIFEST_VERSION = 1


def build(*, source: str, parser: str, url: str, period: str | None = None,
          crawled_at: str | None = None) -> dict:
    """构造 raw_json 的 "manifest" 段(溯源五要素 + 版本)。

    source     快照行的来源(榜单名/来源域), 与 DramaRankSnapshot.source 同值
    parser     产出该行的解析器名(如 "de_parse" / "text+ocr" / "clean")
    url        本次抓取的原文 URL(与 raw_url 同值, 冗余留存: raw_url 会被覆盖)
    period     榜单统计周期 "YYYY-MM-DD~YYYY-MM-DD"; 日快照无周期则传 None
    crawled_at 抓取时刻 ISO8601(秒级); 缺省取当前时刻
    """
    return {
        "v": MANIFEST_VERSION,
        "source": source,
        "parser": parser,
        "url": url,
        "period": period,
        "crawled_at": crawled_at or datetime.now().isoformat(timespec="seconds"),
    }
