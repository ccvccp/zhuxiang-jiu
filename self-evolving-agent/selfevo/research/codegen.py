"""受控代码生成：从模板渲染可执行模块，并做语法/导入校验。

这不是自由形式的代码合成，而是“可验证的模板合成”：模板提供安全的骨架，
参数由方法设计给出；生成后必须通过 AST 解析与导入检查，才能进入实验。
"""

from __future__ import annotations

import ast
import importlib.util
import hashlib
import sys
from pathlib import Path
from string import Template
from typing import Any

from selfevo.research.models import CodeArtifact, MethodSpec


def _provenance_header(method: MethodSpec) -> str:
    """生成溯源注释头，让产物自带「由哪个假设/变体/实验产出」的信息。

    注释不是语句：前置到模板正文之前既不改变模块 docstring，也不影响
    `from __future__` 的合法性（已用探针实证）。同时它让源码哈希携带研究
    上下文，不同研究轮次的产物因此可区分、可追溯。
    """
    params = ", ".join(f"{key}={method.params[key]!r}" for key in sorted(method.params))
    return (
        f"# provenance: hypothesis={method.hypothesis_id}\n"
        f"# provenance: variant={method.variant_name}\n"
        f"# provenance: experiment={method.experiment}\n"
        f"# provenance: params={params}\n"
        "\n"
    )


class CodeGenerator:
    def __init__(self, templates_dir: str | Path, out_dir: str | Path) -> None:
        self.templates_dir = Path(templates_dir)
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def generate(self, method: MethodSpec) -> CodeArtifact:
        template_path = self.templates_dir / method.template
        if not template_path.exists():
            raise FileNotFoundError(template_path)
        body = Template(template_path.read_text(encoding="utf-8")).substitute(**method.params)
        source = _provenance_header(method) + body
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:10]
        module_name = f"{method.hypothesis_id.lower()}_{method.variant_name}_{digest}".replace("-", "_")
        path = self.out_dir / f"{module_name}.py"
        path.write_text(source, encoding="utf-8")

        syntax_ok = True
        error = None
        try:
            ast.parse(source)
        except SyntaxError as exc:
            syntax_ok = False
            error = f"{exc.__class__.__name__}: {exc}"

        classes: list[str] = []
        import_ok = False
        if syntax_ok:
            try:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError("无法创建模块 spec")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                classes = [
                    name
                    for name, obj in vars(module).items()
                    if isinstance(obj, type) and obj.__module__ == module_name
                ]
                import_ok = True
            except Exception as exc:  # noqa: BLE001
                error = f"{exc.__class__.__name__}: {exc}"

        return CodeArtifact(
            path=str(path),
            module_name=module_name,
            template=method.template,
            params=dict(method.params),
            syntax_ok=syntax_ok,
            import_ok=import_ok,
            classes=classes,
            sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
            error=error,
        )
