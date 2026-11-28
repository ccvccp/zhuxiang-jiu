# -*- coding: utf-8 -*-
"""第 57 章入口 B /review: 对 PR 差异做确定性静态扫描。

三条纪律:
1. **不接受调用方自带正则**: rules 参数只能"选中"内置规则代码, 否则一个恶意
   正则就能把审查接口变成 ReDoS 放大器;
2. **只扫新增行**: 删除行与上下文行不参与判定, 结论对齐"本次变更新引入了什么";
3. **不假装调模型**: 全流程纯本地正则, 无外部依赖, 结果可复现。

注意: 这是启发式门禁, 不是完整的 SAST; 命中即提示, 结论 block 只由 high 触发。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"

CONCLUSION_BLOCK = "block"
CONCLUSION_WARN = "warn"
CONCLUSION_PASS = "pass"

MAX_DIFF_CHARS = 1_000_000
MAX_FINDINGS = 200
TEXT_KEEP = 120

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(.+?)(?:\t.*)?$")


@dataclass(frozen=True)
class Rule:
    """一条内置规则: 代码稳定, 供调用方按代码选中/屏蔽。"""

    code: str
    severity: str
    message: str
    pattern: re.Pattern[str]


RULES: tuple[Rule, ...] = (
    Rule(
        "HIVE001",
        SEVERITY_HIGH,
        "禁止用 eval/exec/compile 解析外部输入",
        re.compile(r"\b(?:eval|exec|compile)\s*\("),
    ),
    Rule(
        "HIVE002",
        SEVERITY_HIGH,
        "禁止 subprocess 使用 shell=True",
        re.compile(r"shell\s*=\s*True"),
    ),
    Rule(
        "HIVE003",
        SEVERITY_HIGH,
        "禁止 os.system / os.popen 拼接命令",
        re.compile(r"\bos\.(?:system|popen)\s*\("),
    ),
    Rule(
        "HIVE004",
        SEVERITY_HIGH,
        "疑似硬编码密钥(应走环境变量或配置中心)",
        re.compile(
            r"(?i)\b(?:api[_-]?key|apikey|secret|password|passwd|token|private[_-]?key)"
            r"\b\s*[=:]\s*[\"'][^\"']{8,}[\"']"
        ),
    ),
    Rule(
        "HIVE005",
        SEVERITY_HIGH,
        "禁止关闭 TLS 校验",
        re.compile(r"verify\s*=\s*False|_create_unverified_context"),
    ),
    Rule(
        "HIVE006",
        SEVERITY_HIGH,
        "禁止反序列化不可信数据(pickle/marshal/unsafe yaml)",
        re.compile(r"\b(?:pickle|marshal)\.loads?\s*\(|(?<!Safe)yaml\.load\s*\("),
    ),
    Rule(
        "HIVE007",
        SEVERITY_HIGH,
        "疑似 SQL 字符串拼接(应使用占位符 + 参数绑定)",
        re.compile(
            r"\.(?:execute|executemany)\s*\(\s*(?:f[\"']|[A-Za-z_][\w.]*\s*(?:%|\+)"
            r"|[\"'][^\"']*[\"']\s*(?:%|\.format\s*\())"
        ),
    ),
    Rule(
        "HIVE008",
        SEVERITY_MEDIUM,
        "md5/sha1 不得用于口令/签名/完整性校验",
        re.compile(r"\b(?:md5|sha1)\s*\("),
    ),
    Rule(
        "HIVE009",
        SEVERITY_MEDIUM,
        "路径拼接未校验是否仍在预期根目录内",
        re.compile(r"\bopen\s*\(\s*(?:os\.path\.join\s*\(|[A-Za-z_][\w.]*\s*\+|f[\"'])"),
    ),
)

RULE_CODES: tuple[str, ...] = tuple(rule.code for rule in RULES)
_BY_CODE: dict[str, Rule] = {rule.code: rule for rule in RULES}


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    code: str
    severity: str
    message: str
    text: str

    def to_dict(self) -> dict[str, object]:
        return {
            "file": self.file,
            "line": self.line,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "text": self.text,
        }


def select_rules(codes: object = None) -> tuple[Rule, ...]:
    """按规则代码选中内置规则; 未知代码直接拒绝(不做静默忽略)。"""
    if codes is None:
        return RULES
    if isinstance(codes, str):
        codes = [codes]
    if not isinstance(codes, (list, tuple, set)):
        raise ValueError("rules 必须是规则代码数组")
    picked: list[Rule] = []
    for code in codes:
        rule = _BY_CODE.get(str(code).strip().upper())
        if rule is None:
            raise ValueError(f"未知规则代码 {code}, 可用: {', '.join(RULE_CODES)}")
        if rule not in picked:
            picked.append(rule)
    if not picked:
        raise ValueError("rules 不能为空; 如需全量请省略该字段")
    return tuple(picked)


def scan(diff: str, rules: object = None) -> dict[str, object]:
    """扫描 unified diff 的新增行, 返回 findings / candidate_count / conclusion。"""
    if not isinstance(diff, str):
        raise ValueError("diff 必须是字符串")
    if len(diff) > MAX_DIFF_CHARS:
        raise ValueError(f"diff 超过 {MAX_DIFF_CHARS} 字符上限, 请拆分 PR")

    picked = select_rules(rules)
    findings: list[Finding] = []
    truncated = False
    file = ""
    line_no = 0

    for raw in diff.splitlines():
        if raw.startswith("+++"):
            match = _FILE_RE.match(raw)
            if match:
                file = match.group(1).strip()
            continue
        if raw.startswith("---") or raw.startswith("diff ") or raw.startswith("index "):
            continue
        hunk = _HUNK_RE.match(raw)
        if hunk:
            line_no = int(hunk.group(1))
            continue
        if not raw:
            continue
        marker, body = raw[0], raw[1:]
        if marker == "+":
            if not truncated:
                for rule in picked:
                    if not rule.pattern.search(body):
                        continue
                    findings.append(
                        Finding(
                            file=file or "<unknown>",
                            line=line_no,
                            code=rule.code,
                            severity=rule.severity,
                            message=rule.message,
                            text=body.strip()[:TEXT_KEEP],
                        )
                    )
                    if len(findings) >= MAX_FINDINGS:
                        truncated = True
                        break
            line_no += 1
        elif marker == " ":
            line_no += 1

    high = any(item.severity == SEVERITY_HIGH for item in findings)
    if high:
        conclusion = CONCLUSION_BLOCK
    elif findings:
        conclusion = CONCLUSION_WARN
    else:
        conclusion = CONCLUSION_PASS

    return {
        "findings": [item.to_dict() for item in findings],
        "candidate_count": len({item.code for item in findings}),
        "conclusion": conclusion,
        "truncated": truncated,
        "rules": [rule.code for rule in picked],
    }
