"""Prompt 约束组装引擎(原子化约束 + 运行时组装)

设计(源自 Agent 基建方案文档第三命题, Python 落地版):
    - 原子约束: constraints/*.yaml, 每条自带 activates_when/priority/
      conflicts_with/requires/template
    - 组装流程: 场景分类 -> 条件筛选 -> requires 递归拉取 ->
      冲突消解(高优先级胜出并记录) -> 按优先级渲染注入
    - 兜底: 约束集为空抛 SceneAmbiguityError(列候选场景供确认)

条件 DSL(白名单求值, 禁 eval):
    scene == "TOOL"           场景精确匹配
    scene in ["A", "B"]       场景集合匹配
    tags includes "deploy"    标签包含
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

try:
    import yaml  # PyYAML(backend 环境随 fastapi 生态可用)
except ImportError:  # pragma: no cover
    yaml = None

BASELINE_CONSTRAINTS = """通用底线约束(所有场景强制生效, 优先级=∞)
- 禁止 any / unknown / @ts-ignore
- 必须同时生成静态类型与运行时 Schema, 结构完全对齐
- 错误处理遵循 Result 契约
- 遵守《竹香酒项目编码规范 vNext》与《进化检查清单》"""

MAIN_PROMPT_TEMPLATE = """你是竹香酒项目的「依赖与工具函数 Agent」。根据当前任务场景动态调整行为规范。

# 场景
{scene_label}

# 动态约束集(由组装引擎注入, 禁止手动修改)
{assembled_constraints}

# {baseline}"""

_KNOWN_SCENES = ("TOOL", "API", "MODEL", "CONFIG", "DEPLOY", "SPA_PATCH", "MQ_PRODUCER")


class SceneAmbiguityError(ValueError):
    """无法确定场景时抛出, 附候选场景供用户确认"""

    def __init__(self, message: str, candidates: list[str]):
        super().__init__(message)
        self.candidates = candidates


@dataclass
class Constraint:
    id: str
    description: str
    activates_when: list[str]
    priority: int
    conflicts_with: list[str]
    requires: list[str]
    template: str

    @classmethod
    def from_dict(cls, d: dict, source: str = "") -> "Constraint":
        # [进化 2026-10-19] 加载期强校验: 坏约束当场暴露而非组装期静默跳过
        missing = [k for k in ("id", "template") if not d.get(k)]
        if missing:
            raise ValueError(f"约束文件 {source} 缺少必填字段: {missing}")
        return cls(
            id=str(d["id"]),
            description=str(d.get("description", "")),
            activates_when=[str(x) for x in d.get("activates_when", [])],
            priority=int(d.get("priority", 50)),
            conflicts_with=[str(x) for x in d.get("conflicts_with", [])],
            requires=[str(x) for x in d.get("requires", [])],
            template=str(d["template"]),
        )


# ---------------- 条件 DSL 求值(白名单) ----------------
_RE_EQ = re.compile(r'^scene\s*==\s*"([A-Za-z_]+)"$')
_RE_IN = re.compile(r'^scene\s+in\s+\[([^\]]+)\]$')
_RE_TAG = re.compile(r'^tags\s+includes\s+"([A-Za-z_\-]+)"$')


def evaluate_condition(cond: str, scene: str, tags: set[str]) -> bool:
    cond = cond.strip()
    if m := _RE_EQ.match(cond):
        return scene == m.group(1)
    if m := _RE_IN.match(cond):
        items = {s.strip().strip('"') for s in m.group(1).split(",")}
        return scene in items
    if m := _RE_TAG.match(cond):
        return m.group(1) in tags
    raise ValueError(f"无法识别的条件表达式: {cond!r}")


# ---------------- 加载 ----------------
def load_constraints(dirpath: str | None = None) -> list[Constraint]:
    if yaml is None:  # pragma: no cover
        raise RuntimeError("需要 PyYAML: python -m pip install pyyaml")
    dirpath = dirpath or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "constraints")
    out = []
    for fn in sorted(os.listdir(dirpath)):
        if not fn.endswith((".yaml", ".yml")):
            continue
        with open(os.path.join(dirpath, fn), encoding="utf-8") as fp:
            data = yaml.safe_load(fp) or {}
        out.append(Constraint.from_dict(data, source=fn))
    ids = [c.id for c in out]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"约束 id 重复: {sorted(dupes)}")
    # requires 引用完整性
    for c in out:
        for r in c.requires:
            if r not in ids:
                raise ValueError(f"约束 {c.id} requires 不存在项: {r}")
    return out


# ---------------- 组装 ----------------
@dataclass
class AssembleResult:
    prompt: str
    activated: list[str]
    dropped_by_conflict: dict[str, str] = field(default_factory=dict)


def _resolve_requires(all_by_id: dict[str, Constraint],
                      activated: list[Constraint]) -> list[Constraint]:
    result: dict[str, Constraint] = {}
    queue = list(activated)
    while queue:
        c = queue.pop(0)
        if c.id in result:
            continue
        result[c.id] = c
        for rid in c.requires:
            dep = all_by_id.get(rid)
            if dep and dep.id not in result:
                queue.append(dep)
    return list(result.values())


def _resolve_conflicts(constraints: list[Constraint]) -> tuple[list[Constraint], dict[str, str]]:
    kept: dict[str, Constraint] = {}
    dropped: dict[str, str] = {}
    # 高优先级先进场, 低优先级撞冲突即被丢弃
    for c in sorted(constraints, key=lambda x: -x.priority):
        clash = next((k for k in kept if k in c.conflicts_with or c.id in kept[k].conflicts_with), None)
        if clash:
            dropped[c.id] = f"与 {clash}(priority={kept[clash].priority}) 冲突"
            continue
        kept[c.id] = c
    return list(kept.values()), dropped


def assemble_constraints(all_constraints: list[Constraint], scene: str,
                         tags: set[str] | None = None) -> tuple[list[Constraint], dict[str, str]]:
    tags = tags or set()
    activated = [c for c in all_constraints
                 if any(evaluate_condition(cond, scene, tags)
                        for cond in c.activates_when)]
    if not activated:
        raise SceneAmbiguityError(
            f"场景 {scene!r}(tags={sorted(tags)}) 未命中任何约束, 请确认场景",
            candidates=list(_KNOWN_SCENES))
    with_deps = _resolve_requires({c.id: c for c in all_constraints}, activated)
    resolved, dropped = _resolve_conflicts(with_deps)
    return sorted(resolved, key=lambda c: -c.priority), dropped


def build_system_prompt(scene: str, tags: set[str] | None = None,
                        constraints: list[Constraint] | None = None,
                        baseline: str = BASELINE_CONSTRAINTS) -> AssembleResult:
    """主入口: 组装动态约束并渲染完整 System Prompt"""
    constraints = constraints if constraints is not None else load_constraints()
    resolved, dropped = assemble_constraints(constraints, scene, tags)
    body = "\n\n".join(
        f"### {c.id}({c.description}) [priority={c.priority}]\n{c.template.strip()}"
        for c in resolved)
    prompt = MAIN_PROMPT_TEMPLATE.format(
        scene_label=scene + (f" tags={sorted(tags)}" if tags else ""),
        assembled_constraints=body, baseline=baseline)
    return AssembleResult(prompt=prompt, activated=[c.id for c in resolved],
                          dropped_by_conflict=dropped)
