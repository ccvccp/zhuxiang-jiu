# Submission Package

- Decision: **submit**
- Meta-review: 3.89 / major_revision
- Anonymous manuscript: `manuscript_anonymous.docx`
- Anonymous PDF: `manuscript_anonymous.pdf`
- LaTeX source: `manuscript.tex`
- Cover letter: `cover_letter.md`
- Response to reviewers: `rebuttal.md`
- Revision plan: `revision_plan.md`
- Venue: `NeurIPS-style (double-blind)`（8 页正文 + 参考文献）
- Venue profile: `venue_profile.json`
- Submission metadata: `submission_metadata.json`
- Reproducibility checklist: `reproducibility_checklist.md`

## Gate checks

| Check | Passed | Detail |
| --- | --- | --- |
| manuscript_sections | True | 章节完整 |
| references | True | 7 条参考文献（要求 ≥5） |
| venue_profile | True | 目标 venue: NeurIPS-style (double-blind)（8 页正文 / 9 页总计） |
| citation_keys | True | 最大引用编号 [7] ≤ 参考文献数 7 |
| reference_metadata | True | 所有参考文献均含年份 |
| abstract_length | True | 摘要约 161 单位（上限 300） |
| tables | True | 6 张表（要求 ≥2） |
| figures | True | 2 张图（要求 ≥1） |
| robustness | True | 多种子稳健性 n_seeds=10（要求 ≥5） |
| external_validation | True | 包含第二任务族外部复现（10 次划分） |
| statistics | True | 至少一组配对区间/置信下界 |
| code_artifacts | True | 6/6 个生成模块通过导入检查 |
| reproducibility | True | 论文含复现命令与种子说明 |
| limitations | True | 包含有效性威胁与局限 |
| anonymity | True | 投稿包提供匿名版本（Anonymous Authors） |
| anonymity_scan | True | 匿名页含 Anonymous Authors 且未发现邮箱 |
| peer_review | True | 元评审 3.89 / major_revision（要求 ≥3.0 且非 reject） |
| numeric_consistency | True | 摘要数字均可在结果 JSON 中找到 |
| length | True | 约 3232 词（上限 9000，仅作版面预警） |
| page_limit | True | 9 页（上限 9，含参考文献；venue=neurips） |

- Bundle: `submission_bundle_neurips.zip`（SHA-256 `979c2dd4dc22dc8c…`）