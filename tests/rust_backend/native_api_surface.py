"""Extract the public API surface of the native extension from its type stub.

The snapshot in ``native_api_surface.json`` pins the Python-facing API while
``endoreg_rust_backend`` is split into pyo3-free workspace crates
(feature ``hub_intake_gateway``, criterion ``crate_workspace_split``).

Regenerate the snapshot only for an intentional API change:

    .devenv/state/venv/bin/python -m tests.rust_backend.native_api_surface --write
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from typing import TypedDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
STUB_PATH = REPOSITORY_ROOT / "endoreg_db" / "endoreg_rust_backend.pyi"
SNAPSHOT_PATH = Path(__file__).with_name("native_api_surface.json")


class MemberSurface(TypedDict):
    kind: str
    signature: str
    decorators: list[str]


class ClassSurface(TypedDict):
    bases: list[str]
    members: dict[str, MemberSurface]


class ApiSurface(TypedDict):
    functions: dict[str, MemberSurface]
    classes: dict[str, ClassSurface]


def _is_public(name: str) -> bool:
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _function_surface(node: ast.FunctionDef | ast.AsyncFunctionDef) -> MemberSurface:
    returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return {
        "kind": "function",
        "signature": f"({ast.unparse(node.args)}){returns}",
        "decorators": [ast.unparse(item) for item in node.decorator_list],
    }


def _class_surface(node: ast.ClassDef) -> ClassSurface:
    members: dict[str, MemberSurface] = {}
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_public(item.name):
                members[item.name] = _function_surface(item)
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            if _is_public(item.target.id):
                members[item.target.id] = {
                    "kind": "attribute",
                    "signature": ast.unparse(item.annotation),
                    "decorators": [],
                }
    return {
        "bases": [ast.unparse(base) for base in node.bases],
        "members": dict(sorted(members.items())),
    }


def stub_api_surface(stub_path: Path = STUB_PATH) -> ApiSurface:
    """Return the public functions and classes declared in the native stub."""
    module = ast.parse(stub_path.read_text(encoding="utf-8"), filename=str(stub_path))
    functions: dict[str, MemberSurface] = {}
    classes: dict[str, ClassSurface] = {}
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_public(node.name):
                functions[node.name] = _function_surface(node)
        elif isinstance(node, ast.ClassDef) and _is_public(node.name):
            classes[node.name] = _class_surface(node)
    return {
        "functions": dict(sorted(functions.items())),
        "classes": dict(sorted(classes.items())),
    }


def load_snapshot(snapshot_path: Path = SNAPSHOT_PATH) -> ApiSurface:
    return json.loads(snapshot_path.read_text(encoding="utf-8"))


def write_snapshot(snapshot_path: Path = SNAPSHOT_PATH) -> None:
    snapshot_path.write_text(
        json.dumps(stub_api_surface(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="Regenerate the committed snapshot."
    )
    arguments = parser.parse_args()
    if arguments.write:
        write_snapshot()
    else:
        print(json.dumps(stub_api_surface(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
