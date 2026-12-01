"""Inventory Python call sites for the rust_django_independent_logic review."""

from __future__ import annotations

import argparse
import ast
import builtins
import importlib.util
import json
import os
import subprocess
import sys
import tokenize
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

SOURCE_ROOTS = ("endoreg_db", "workflow", "manage.py")
SIGNAL_PREFIXES = {
    "django": ("django", "endoreg_db.models", "rest_framework", "ninja"),
    "ai": (
        "endoreg_db.services.ai",
        "endoreg_db.utils.ai",
        "lx_ai_core",
        "lx_anonymizer",
        "pytorch_lightning",
        "torch",
        "torchvision",
    ),
    "rust": ("endoreg_db.endoreg_rust_backend", "endoreg_db.utils.rust_backend"),
}


@dataclass(frozen=True, slots=True)
class Reference:
    kind: Literal["import", "local", "builtin", "dynamic"]
    target: str | None = None


DYNAMIC = Reference("dynamic")


@dataclass(frozen=True, slots=True)
class Call:
    line: int
    column: int
    spelling: str | None
    reference: Reference
    signal: str | None


@dataclass(slots=True)
class Function:
    name: str
    line: int
    column: int
    calls: list[Call] = field(default_factory=list[Call])

    @property
    def signals(self) -> list[str]:
        return sorted({call.signal for call in self.calls if call.signal is not None})


@dataclass(slots=True)
class Source:
    path: str
    module: str
    scope: str
    functions: list[Function]
    module_calls: list[Call]


def _name_parts(node: ast.expr) -> list[str]:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        prefix = _name_parts(node.value)
        if prefix:
            return [*prefix, node.attr]
    return []


class Bindings(ast.NodeVisitor):
    """Collect possible lexical bindings without executing Python."""

    def __init__(self, package: str, qualifier: str) -> None:
        self.package = package
        self.qualifier = qualifier
        self.names: dict[str, set[Reference | tuple[str, ...]]] = {}

    def _add(self, name: str, reference: Reference | tuple[str, ...]) -> None:
        self.names.setdefault(name, set()).add(reference)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.partition(".")[0]
            name = alias.asname or root
            self._add(name, Reference("import", alias.name if alias.asname else root))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level:
            module = importlib.util.resolve_name(
                "." * node.level + module, self.package
            )
        for alias in node.names:
            self._add(
                alias.asname or alias.name,
                Reference("import", f"{module}.{alias.name}"),
            )

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._add(node.id, DYNAMIC)

    def _assign(self, target: ast.expr, value: ast.expr | None) -> None:
        parts = tuple(_name_parts(value)) if value is not None else ()
        if isinstance(target, ast.Name) and parts:
            self._add(target.id, parts)
        else:
            self.visit(target)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._assign(target, node.value)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assign(node.target, node.value)
        if node.value is not None:
            self.visit(node.value)

    def visit_arguments(self, node: ast.arguments) -> None:
        for parameter in (
            *node.posonlyargs,
            *node.args,
            *node.kwonlyargs,
            node.vararg,
            node.kwarg,
        ):
            if parameter is not None:
                self._add(parameter.arg, DYNAMIC)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self._add(node.name, DYNAMIC)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._add(node.name, DYNAMIC)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self._add(node.name, DYNAMIC)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self._add(node.rest, DYNAMIC)
        self.generic_visit(node)

    def visit_FunctionDef(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    ) -> None:
        self._add(node.name, Reference("local", f"{self.qualifier}.{node.name}"))

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return

    def visit_ListComp(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        # Comprehension targets are local to the implicit function.
        for child in ast.walk(node):
            if isinstance(child, ast.NamedExpr):
                self.visit(child.target)

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp


@dataclass(slots=True)
class Scope:
    bindings: Bindings
    parent: Scope | None = None
    is_class: bool = False

    def resolve(
        self, parts: list[str], followed: frozenset[tuple[int, str]] = frozenset()
    ) -> Reference:
        if not parts:
            return DYNAMIC
        root, *suffix = parts
        names = self.bindings.names
        if root not in names:
            if "*" in names:
                return DYNAMIC
            if self.parent is not None:
                return self.parent.resolve(parts, followed)
            if not suffix and hasattr(builtins, root):
                return Reference("builtin", f"builtins.{root}")
            return DYNAMIC
        references = names[root]
        if len(references) != 1:
            return DYNAMIC
        reference = next(iter(references))
        if isinstance(reference, tuple):
            key = (id(self), root)
            if key in followed:
                return DYNAMIC
            return self.resolve([*reference, *suffix], followed | {key})
        if reference.target is None or (reference.kind == "local" and suffix):
            return DYNAMIC
        return Reference(reference.kind, ".".join([reference.target, *suffix]))

    def enclosing_function_scope(self) -> Scope | None:
        if self.is_class:
            return self.parent
        return self


def _call_signal(reference: Reference) -> str | None:
    if reference.kind != "import" or reference.target is None:
        return None
    target = reference.target
    for signal, prefixes in SIGNAL_PREFIXES.items():
        if any(
            target == prefix or target.startswith(f"{prefix}.") for prefix in prefixes
        ):
            return signal
    return None


class CallInventory(ast.NodeVisitor):
    def __init__(self, module: str, package: str, tree: ast.Module) -> None:
        self.package = package
        self.qualifier = module
        self.scope = Scope(Bindings(package, module))
        self.scope.bindings.visit(tree)
        self.module_calls: list[Call] = []
        self.functions: list[Function] = []
        self.calls = self.module_calls
        self.visit(tree)

    def _record_call(self, callee: ast.expr, line: int, column: int) -> None:
        parts = _name_parts(callee)
        reference = self.scope.resolve(parts)
        self.calls.append(
            Call(
                line,
                column,
                ".".join(parts) if parts else None,
                reference,
                _call_signal(reference),
            )
        )

    def visit_Call(self, node: ast.Call) -> None:
        self._record_call(node.func, node.lineno, node.col_offset)
        self.generic_visit(node)

    def _visit_decorator(self, decorator: ast.expr) -> None:
        # Python calls the resulting value of both bare and call-form decorators.
        self._record_call(decorator, decorator.lineno, decorator.col_offset)
        self.visit(decorator)

    def _visit_scoped(self, nodes: list[ast.AST], scope: Scope, qualifier: str) -> None:
        original_scope, original_qualifier = self.scope, self.qualifier
        self.scope, self.qualifier = scope, qualifier
        for node in nodes:
            self.visit(node)
        self.scope, self.qualifier = original_scope, original_qualifier

    def _visit_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda, name: str
    ) -> None:
        self.visit(node.args)
        if isinstance(node, ast.Lambda):
            body: list[ast.AST] = [node.body]
        else:
            body = list(node.body)
            for decorator in node.decorator_list:
                self._visit_decorator(decorator)
            for outer in [*node.type_params, node.returns]:
                if outer is not None:
                    self.visit(outer)
        qualified = f"{self.qualifier}.{name}"
        function = Function(qualified, node.lineno, node.col_offset)
        self.functions.append(function)
        bindings = Bindings(self.package, f"{qualified}.<locals>")
        bindings.visit(node.args)
        for statement in body:
            bindings.visit(statement)
        previous_calls = self.calls
        self.calls = function.calls
        self._visit_scoped(
            body,
            Scope(bindings, self.scope.enclosing_function_scope()),
            bindings.qualifier,
        )
        self.calls = previous_calls

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._visit_function(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_function(node, "<lambda>")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self._visit_decorator(decorator)
        for outer in [
            *node.bases,
            *node.keywords,
            *node.type_params,
        ]:
            self.visit(outer)
        bindings = Bindings(self.package, f"{self.qualifier}.{node.name}")
        for statement in node.body:
            bindings.visit(statement)
        self._visit_scoped(
            list(node.body),
            Scope(bindings, self.scope.enclosing_function_scope(), is_class=True),
            bindings.qualifier,
        )

    def visit_ListComp(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        previous_scope = self.scope
        for generator in node.generators:
            self.visit(generator.iter)
            bindings = Bindings(self.package, self.qualifier)
            bindings.visit(generator.target)
            self.scope = Scope(bindings, self.scope.enclosing_function_scope())
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.scope = previous_scope

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp


def _scope(path: PurePosixPath) -> str:
    if (
        path == PurePosixPath("endoreg_db/config/settings/test.py")
        or path.is_relative_to("endoreg_db/factories")
        or "tests" in path.parts
        or path.name.startswith("test_")
    ):
        return "test_support"
    if path == PurePosixPath("endoreg_db/config/settings/dev.py"):
        return "development"
    if "migrations" in path.parts:
        return "django_migration"
    return "production_review"


def scan_source(path: PurePosixPath, source: str) -> Source:
    """Return exact source locations and syntactic call references."""
    module = ".".join(path.with_suffix("").parts)
    package = module.rpartition(".")[0]
    if path.name == "__init__.py":
        module = package
    tree = ast.parse(source, filename=path.as_posix())
    inventory = CallInventory(module, package, tree)
    for calls in [
        inventory.module_calls,
        *(item.calls for item in inventory.functions),
    ]:
        calls.sort(key=lambda call: (call.line, call.column))
    return Source(
        path=path.as_posix(),
        module=module,
        scope=_scope(path),
        functions=sorted(
            inventory.functions, key=lambda item: (item.line, item.column)
        ),
        module_calls=inventory.module_calls,
    )


def _discover(root: Path, scope: PurePosixPath) -> list[PurePosixPath]:
    paths = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *SOURCE_ROOTS,
        ],
        cwd=root,
        capture_output=True,
        check=True,
    )
    return sorted(
        {
            path
            for raw in paths.stdout.split(b"\0")
            if raw
            and (path := PurePosixPath(os.fsdecode(raw))).is_relative_to(scope)
            and (root / path).is_file()
        }
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Follow imported and dynamic calls and inspect mixed bodies before marking any path reviewed in CodeQuality.yml.",
    )
    parser.add_argument(
        "--scope",
        type=PurePosixPath,
        default=PurePosixPath("."),
        help="Limit to a repository-relative source path.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Omit individual call and function records.",
    )
    args = parser.parse_args()
    scope: PurePosixPath = args.scope
    if scope.is_absolute() or ".." in scope.parts:
        parser.error("--scope must be a path inside the repository")

    root = Path(__file__).resolve().parents[1]
    sources: list[Source] = []
    workflow_dsl: list[str] = []
    paths = _discover(root, scope)
    if not paths:
        parser.error("--scope matched no repository Python or workflow sources")
    for path in paths:
        if path.suffix == ".py":
            with tokenize.open(root / path) as stream:
                sources.append(scan_source(path, stream.read()))
        elif path.name == "Snakefile" or path.suffix == ".smk":
            workflow_dsl.append(path.as_posix())

    production = [
        function
        for source in sources
        if source.scope == "production_review"
        for function in source.functions
    ]
    report: dict[str, object] = {
        "schema_version": 1,
        "scope_path": scope.as_posix(),
        "python_source_roots": SOURCE_ROOTS,
        "manual_workflow_dsl_review": workflow_dsl,
        "summary": {
            "python_files_by_scope": dict(Counter(source.scope for source in sources)),
            "functions_by_scope": dict(
                Counter(source.scope for source in sources for _ in source.functions)
            ),
            "production_functions_by_direct_call_signal": dict(
                Counter(
                    "+".join(function.signals) or "no_signal" for function in production
                )
            ),
            "production_functions_with_dynamic_calls": sum(
                any(call.reference.kind == "dynamic" for call in function.calls)
                for function in production
            ),
        },
        "limitations": [
            "Scope is based on repository paths and does not establish reachability.",
            "Direct call signals include unambiguous lexical imports and simple assignment aliases. They do not account for execution order or prove runtime targets.",
            "Dynamic receivers, callbacks, re-exported call targets, workflow DSL and business logic in mixed bodies require manual review.",
            "Source lines are one-based and byte columns are zero-based.",
        ],
    }
    if not args.summary:
        report["sources"] = [asdict(source) for source in sources]
    json.dump(report, sys.stdout, ensure_ascii=True, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
