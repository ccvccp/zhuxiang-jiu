"""论文撰写：从调研、方法、实验结果生成 Markdown 与 DOCX 草稿。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from selfevo.research.models import CodeArtifact, Finding, LiteratureHit, ExperimentResult
from selfevo.utils import ensure_dir


@dataclass
class PaperTable:
    caption: str
    headers: list[str]
    rows: list[list[str]]


@dataclass
class PaperFigure:
    caption: str
    path: str


@dataclass
class PaperSection:
    heading: str
    paragraphs: list[str] = field(default_factory=list)
    tables: list[PaperTable] = field(default_factory=list)
    figures: list[PaperFigure] = field(default_factory=list)
    level: int = 1


@dataclass
class PaperDraft:
    title: str
    authors: str
    abstract: str
    sections: list[PaperSection]
    references: list[str]
    base_dir: Path | None = None

    def _resolve(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute() or self.base_dir is None:
            return p
        return Path(self.base_dir) / p

    def to_markdown(self) -> str:
        lines = [f"# {self.title}", "", self.authors, "", "## 摘要", "", self.abstract, ""]
        for section in self.sections:
            marker = "#" * (section.level + 1)
            lines.append(f"{marker} {section.heading}")
            lines.append("")
            for paragraph in section.paragraphs:
                lines.append(paragraph)
                lines.append("")
            for figure in section.figures:
                lines.append(f"![{figure.caption}]({figure.path})")
                lines.append("")
                lines.append(f"*{figure.caption}*")
                lines.append("")
            for table in section.tables:
                lines.append(f"**{table.caption}**")
                lines.append("")
                lines.append("| " + " | ".join(table.headers) + " |")
                lines.append("|" + "|".join(["---"] * len(table.headers)) + "|")
                for row in table.rows:
                    lines.append("| " + " | ".join(str(c) for c in row) + " |")
                lines.append("")
        lines.append("## 参考文献")
        lines.append("")
        for i, ref in enumerate(self.references, start=1):
            lines.append(f"[{i}] {ref}")
        lines.append("")
        return "\n".join(lines)

    def to_docx(self, path: str | Path) -> Path | None:
        try:
            from docx import Document
            from docx.oxml import OxmlElement
            from docx.oxml.ns import qn
            from docx.shared import Inches, Pt
        except ImportError:
            return None
        doc = Document()
        style = doc.styles["Normal"]
        style.font.name = "Microsoft YaHei"
        style.font.size = Pt(10.5)
        style.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")

        doc.add_heading(self.title, level=0)
        doc.add_paragraph(self.authors)
        doc.add_heading("摘要", level=1)
        doc.add_paragraph(self.abstract)
        for section in self.sections:
            heading = doc.add_heading(section.heading, level=section.level)
            heading.paragraph_format.keep_with_next = True
            for paragraph in section.paragraphs:
                doc.add_paragraph(paragraph.replace("**", ""))
            for figure in section.figures:
                image_path = self._resolve(figure.path)
                if image_path.exists():
                    doc.add_picture(str(image_path), width=Inches(6.2))
                    fig_cap = doc.add_paragraph(figure.caption)
                    fig_cap.alignment = 1
                    if fig_cap.runs:
                        fig_cap.runs[0].italic = True
            for table in section.tables:
                if len(table.rows) > 8:
                    doc.add_page_break()
                cap = doc.add_paragraph(table.caption)
                cap.runs[0].italic = True
                cap.paragraph_format.keep_with_next = True
                t = doc.add_table(rows=1, cols=len(table.headers))
                t.style = "Table Grid"
                header_tr = t.rows[0]._tr.get_or_add_trPr()
                header_tr.append(OxmlElement("w:tblHeader"))
                for j, header in enumerate(table.headers):
                    cell = t.rows[0].cells[j]
                    cell.text = str(header)
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
                for row in table.rows:
                    cells = t.add_row().cells
                    for j, value in enumerate(row):
                        cells[j].text = str(value)
                for row in t.rows:
                    tr_pr = row._tr.get_or_add_trPr()
                    tr_pr.append(OxmlElement("w:cantSplit"))
        doc.add_heading("参考文献", level=1)
        for i, ref in enumerate(self.references, start=1):
            doc.add_paragraph(f"[{i}] {ref}")
        p = Path(path)
        ensure_dir(p.parent)
        doc.save(p)
        return p


def build_paper(
    theme: str,
    hits: Sequence[LiteratureHit],
    gaps: Sequence[Any],
    results: Sequence[ExperimentResult],
    findings: Sequence[Finding],
    code_artifacts: Sequence[CodeArtifact],
    base_dir: str | Path | None = None,
) -> PaperDraft:
    refs = [hit.note for hit in hits]
    cite = {note.id: i for i, note in enumerate(refs, start=1)}

    def c(note_id: str) -> str:
        return f"[{cite.get(note_id, 1)}]"

    by_exp = {r.experiment: r for r in results}
    by_hyp = {f.hypothesis_id: f for f in findings}
    title = f"{theme}：一个可审计的自主研究闭环"
    authors = "SelfEvo Research Agent（自动生成草稿，待人工复核）"

    h1 = by_hyp.get("H1")
    h2 = by_hyp.get("H2")
    abstract_bits = [
        "本文研究自建 AI 模型的自进化 Agent 如何在少人工干预下完成"
        "“文献调研—方法设计—代码编写—实验分析—论文撰写—自我迭代”的闭环。",
        "我们实现了一个由假设议程驱动的自主研究流水线：本地文献检索与缺口抽取、"
        "受控代码生成、可复现实验、统计分析与论文草稿生成，并把每轮结论写回议程。",
    ]
    if h1:
        abstract_bits.append(
            f"在预判实验中，混合 LSTM+岭回归将留出 MAE 从 "
            f"{h1.evidence.get('test_mae_lstm', 0):.4f} 降至 {h1.evidence.get('test_mae_hybrid', 0):.4f}；"
            f"该假设{'得到支持' if h1.supported else '未得到支持'}，"
            + (
                "但未超过最佳单模型（岭回归）。"
                if not h1.evidence.get("beats_best_single", True)
                else "并超过最佳单模型。"
            )
        )
    if h2:
        abstract_bits.append(
            f"在门禁阈值实验中，提高 floor 的收益与代价同时存在："
            f"pass@1 误接收下降 {h2.evidence.get('pass_false_accept_reduction', 0) * 100:.1f}%，"
            f"真接收损失 {h2.evidence.get('pass_true_accept_loss', 0) * 100:.1f}pp；"
            f"该假设{'得到支持' if h2.supported else '未得到支持'}。"
        )
    h3 = by_hyp.get("H3")
    if h3:
        abstract_bits.append(
            f"在多样性选择实验中，选中方案真实效用变化 "
            f"{h3.evidence.get('delta', 0):+.4f}；该假设{'得到支持' if h3.supported else '未得到支持'}。"
        )
    h4 = by_hyp.get("H4")
    if h4:
        abstract_bits.append(
            f"在集成策略实验中，固定 0.1 混合的 MAE 为 {h4.evidence.get('fixed_mae', 0):.4f}，"
            f"验证选权为 {h4.evidence.get('selected_mae', 0):.4f}，"
            f"岭回归为 {h4.evidence.get('ridge_mae', 0):.4f}；"
            f"该假设{'得到支持' if h4.supported else '未得到支持'}。"
        )
    h5 = by_hyp.get("H5")
    if h5:
        abstract_bits.append(
            f"在 {h5.evidence.get('n_seeds', 0)} 次稳健性划分中，固定 0.1 的平均 MAE 为 "
            f"{h5.evidence.get('fixed_mean', 0):.4f}，验证选权为 {h5.evidence.get('selected_mean', 0):.4f}；"
            f"该假设{'得到支持' if h5.supported else '未得到支持'}。"
        )
    h6 = by_hyp.get("H6")
    if h6:
        abstract_bits.append(
            f"在第二任务族上，固定 0.1 的平均 MAE 为 {h6.evidence.get('fixed_mean', 0):.4f}，"
            f"岭回归为 {h6.evidence.get('ridge_mean', 0):.4f}，验证选权为 "
            f"{h6.evidence.get('selected_mean', 0):.4f}；"
            f"该假设{'得到支持' if h6.supported else '未得到支持'}。"
        )
    abstract = " ".join(abstract_bits)

    sections: list[PaperSection] = []

    intro = [
        "自进化 Agent 的价值不在于自动改代码，而在于把“缺陷—假设—变更—验证”沉淀为可复利的研究过程。"
        "现有工作多聚焦单点能力（感知、搜索或门禁），缺少一条能在少人工干预下跑通全流程、并留下审计证据的闭环。",
        "本文的贡献有三点：第一，给出一个四段闭环与五级门禁衔接的系统实现；"
        "第二，把研究过程本身抽象为“议程—假设—方法—代码—实验—结论—复审”的可执行流水线；"
        "第三，用两个可复现实验展示该流水线如何产生、检验并修正研究结论。",
    ]
    sections.append(PaperSection("1. 引言", intro))

    related = []
    if refs:
        related.append(
            "本地语料检索显示，相关研究主要集中在群体智能决策、智能代理设计、适应性进化与验收门禁四个方向。"
            + "；".join(
                f"{note.title}{c(note.id)}" for note in refs[:4]
            )
            + "。"
        )
    if gaps:
        related.append(
            "这些工作的共同缺口包括："
            + "；".join(g.description for g in gaps[:3])
            + "。本文的假设议程直接由这些缺口驱动。"
        )
    sections.append(PaperSection("2. 相关工作", related))

    method = [
        "系统由四段闭环与独立验收层组成。闭环侧依次执行：探针采集与缺陷识别、"
        "基于轨迹的进化预判、规则+GA/PSO 的方案生成、理论/代理/全量三级验证；"
        "验收侧把候选变更封装为 ChangeSpec，沿 G0–G4 逐级判定。",
        "自主研究层把上述能力当作“实验平台”：文献检索产出缺口，议程给出假设，"
        "方法设计把假设映射为实验规格，代码生成器从受控模板渲染可执行模块，"
        "实验运行器产出指标与表格，分析器给出支持/否证结论，写作器汇总为论文，"
        "复审器更新议程并决定是否进入下一轮。",
        "代码生成不是自由形式合成，而是“模板 + 参数 + 语法/导入校验”。"
        "生成模块必须通过 AST 解析与导入检查，才能进入实验；这保证自动化不会绕过可执行性约束。",
    ]
    sections.append(PaperSection("3. 方法", method))

    hybrid_artifact = next((a for a in code_artifacts if "hybrid" in a.template), None)
    gate_artifact = next((a for a in code_artifacts if "gate_policy" in a.template), None)
    code_lines = []
    if hybrid_artifact:
        code_lines.append(
            f"混合预判器由 `{Path(hybrid_artifact.path).name}` 实现（语法校验 {hybrid_artifact.syntax_ok}，"
            f"导入校验 {hybrid_artifact.import_ok}），按验证集 MAE 在 LSTM 与岭回归之间选择权重。"
        )
    if gate_artifact:
        code_lines.append(
            f"门禁策略模拟器由 `{Path(gate_artifact.path).name}` 实现，复用配对 bootstrap 判定，"
            "用于比较统一阈值与分类型阈值。"
        )
    sections.append(PaperSection("3.1 生成代码", code_lines, level=2))

    exp_setup = [
        "预判实验使用 48 条合成进化轨迹（288 个状态-动作样本），按轨迹分组留出 20% 作为测试；"
        "比较持续性、岭回归、LSTM 集成与混合预判的 MAE/RMSE/R²。",
    ]
    gate_result = next((r for r in results if r.experiment == "gate_sensitivity"), None)
    if gate_result:
        n_changes = int(gate_result.metrics.get("n_changes", 800))
        exp_setup.append(
            f"门禁实验模拟 {n_changes} 个变更（零效应占 60%），真效应分别服从 decode U(2,12)%、"
            "pass@1 U(0.5,3)pp；每个变更 5 次配对重复，比较统一 3%/1pp 与表 6 的 8%/1.5pp。"
        )
    sections.append(PaperSection("4. 实验设置", exp_setup))

    exp_names = {
        "predictor_benchmark": "混合预判基准",
        "ensemble_strategy_benchmark": "集成策略对比",
        "ensemble_robustness": "集成稳健性",
        "external_replication": "第二任务族复现",
        "gate_sensitivity": "门禁阈值敏感性",
        "selector_benchmark": "多样性选择",
    }
    for i, result in enumerate(results, start=1):
        paragraphs = [f"实验 {i}：{exp_names.get(result.experiment, result.experiment)}；成功判据是否满足：{result.success}。"]
        if result.error:
            paragraphs.append(f"运行错误：{result.error}")
        finding = next((f for f in findings if f.hypothesis_id == result.hypothesis_id), None)
        if finding:
            paragraphs.append(finding.summary)
        tables = [
            PaperTable(t["caption"], list(t["headers"]), [list(map(str, row)) for row in t["rows"]])
            for t in result.tables
        ]
        figures = [
            PaperFigure(f["caption"], f["path"])
            for f in result.figures
        ]
        sections.append(
            PaperSection(
                f"4.{i} {exp_names.get(result.experiment, result.experiment)}",
                paragraphs,
                tables,
                figures,
                level=2,
            )
        )

    discussion = []
    for finding in findings:
        discussion.append(
            f"**{finding.hypothesis_id}**：{'支持' if finding.supported else '未支持'}。{finding.summary}"
        )
    if h1 is not None and not h1.evidence.get("beats_best_single", True):
        discussion.append(
            "H1 虽然在 LSTM 基线上成立，但没有超过最佳单模型岭回归；"
            "这说明“混合”本身不是充分条件，权重选择与集成分工才是关键。"
            "下一轮应比较固定 50/50、按验证集选择、以及堆叠式再训练三种策略，"
            "并把“是否超过最佳单模型”作为硬性成功判据，而不是只与 LSTM 比较。"
        )
    if h5 is not None:
        discussion.append(
            "H5 对 H4 做了跨划分复核：固定 0.1 的平均 MAE 为 "
            f"{h5.evidence.get('fixed_mean', 0):.4f}（std {h5.evidence.get('fixed_std', 0):.4f}），"
            f"岭回归为 {h5.evidence.get('ridge_mean', 0):.4f}，"
            f"验证选权为 {h5.evidence.get('selected_mean', 0):.4f}"
            f"（std {h5.evidence.get('selected_std', 0):.4f}）。"
            "固定 0.1 优于岭回归，但平均不如验证选权；它的价值是低方差，而不是更高均值。"
            "因此 H4 的单次“优于验证选权”不能外推，论文只保留“固定岭回归为主的混合更稳”这一较弱结论。"
        )
    if h6 is not None:
        discussion.append(
            "H6 把同一比较搬到第二任务族（4 类、28 维、深度 2 教师）：固定 0.1 的平均 MAE 为 "
            f"{h6.evidence.get('fixed_mean', 0):.4f}，岭回归为 {h6.evidence.get('ridge_mean', 0):.4f}，"
            f"验证选权为 {h6.evidence.get('selected_mean', 0):.4f}。"
            + (
                "固定 0.1 未能在第二任务族上复现优势，说明 H4/H5 的结论是任务相关的，不能作为通用建议。"
                if not h6.supported
                else "H6 在第二任务族上复现了固定 0.1 的优势，外部效度得到支持。"
            )
        )
    if h2 is not None and not h2.supported:
        discussion.append(
            "H2 的失败并不意味着阈值研究无价值，而是说明“统一提高 floor”不是无条件正确："
            f"pass@1 从 1pp 提到 1.5pp 使误接收下降 "
            f"{h2.evidence.get('pass_false_accept_reduction', 0) * 100:.1f}%，"
            f"但真接收损失 {h2.evidence.get('pass_true_accept_loss', 0) * 100:.1f}pp；"
            f"decode 从 3% 提到 8% 的误接收下降 "
            f"{h2.evidence.get('decode_false_accept_reduction', 0) * 100:.1f}%，"
            f"但真接收损失 {h2.evidence.get('decode_true_accept_loss', 0) * 100:.1f}pp。"
            "在高噪声下，3% 已相当于约 2.2 个标准误，继续提高主要压缩真接收。"
            "更合理的做法是按指标类型、噪声水平和误接收/真接收的业务成本分别定价，而不是全局抬高。"
        )
    if findings:
        discussion.append(
            "这些结果说明：自主研究闭环能够产出可检验的结论，也能产出否证。"
            "否证本身是有价值的——它阻止了“把阈值提高当作无条件正确”的叙事，"
            "并提示后续工作应按指标类型与噪声水平分别定价误接收/真接收。"
        )
    sections.append(PaperSection("5. 讨论", discussion))

    threats = [
        "内部效度：预判实验的轨迹仅 48 条，测试样本数十条，效应估计不稳定；权重在内层验证集选择，降低了测试集泄漏风险，但不能消除。",
        "外部效度：研究原型使用表格基准与合成轨迹，门禁实验使用模拟变更流；结论不能直接外推到真实 LLM 训练/推理。",
        "构念效度：复合效用与门槛阈值是工程口径，不是唯一正确的业务价值函数；误接收/真接收的相对成本需要业务定价。",
        "统计效度：门禁模拟使用 5 次重复与 bootstrap 近似；真实评测的噪声结构、评测集轮换与污染会影响结论。",
        "本文的局限包括：单一批次合成轨迹、单一任务、无真实 LLM 训练/推理接入；稳健性复核仍来自同一批 48 条轨迹，不是独立数据集。",
    ]
    sections.append(PaperSection("6. 有效性威胁", threats))

    conclusion = [
        "本文实现并跑通了“文献调研→方法设计→代码编写→实验分析→论文撰写→自我迭代”的自主研究闭环。"
        "系统在少量人工干预下完成六轮研究：混合预判、门禁阈值、多样性选择、固定混合、跨划分稳健性与第二任务族复现，"
        "并把结论、否证与未决问题写回议程。",
        "下一轮议程包括：多样性验证选择（H3）、真实评测噪声下的门禁复核、"
        "以及在真实训练/推理流水线上验证 ChangeSpec 与 G3/G4 数据链路。",
    ]
    sections.append(PaperSection("7. 结论", conclusion))

    appendix = [
        "所有实验可用 `python -m selfevo research run --cycles 2` 复现；"
        "生成代码位于各轮 `code/` 目录，实验 JSON、图表与论文草稿同目录保存。",
        "本稿由规则化写作器生成，数字来自实验 JSON；提交前需人工复核引用、统计口径与表述。",
    ]
    sections.append(PaperSection("附录：复现与生成代码", appendix))

    references = [note.citation() for note in refs]
    return PaperDraft(
        title=title,
        authors=authors,
        abstract=abstract,
        sections=sections,
        references=references,
        base_dir=Path(base_dir) if base_dir is not None else None,
    )
