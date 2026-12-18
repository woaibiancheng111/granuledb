#!/usr/bin/env python3
"""Reject syntax that needs more than Python 3.9 *at runtime*.

``X | Y`` in a type annotation is fine: every module starts with
``from __future__ import annotations``, so annotations are never evaluated and the union
is plain string data.  What must be rejected is a ``|`` union *outside* an annotation,
where 3.9 raises ``TypeError`` at import, and ``match`` statements, which are a syntax
error on 3.9.

Only ``|`` over type names counts as a union -- ``os.O_RDWR | os.O_CREAT`` is a bitwise
flag combination that works on every Python ever released.

Kept as a script rather than an inline heredoc so it can be run locally before pushing:

    python scripts/check_floor.py
"""

from __future__ import annotations

import ast
import pathlib
import sys
from typing import Iterator, List, Set

TYPE_NAMES = {
    "bool",
    "bytearray",
    "bytes",
    "complex",
    "dict",
    "float",
    "frozenset",
    "int",
    "list",
    "memoryview",
    "object",
    "set",
    "str",
    "tuple",
    "type",
}


def annotation_nodes(tree: ast.AST) -> Set[int]:
    """Ids of every node that sits inside an annotation, which 3.9 never evaluates."""
    found: Set[int] = set()
    for node in ast.walk(tree):
        for field in ("annotation", "returns"):
            sub = getattr(node, field, None)
            if isinstance(sub, ast.AST):
                for inner in ast.walk(sub):
                    found.add(id(inner))
    return found


def operands(node: ast.expr) -> Iterator[ast.expr]:
    """Flatten a ``|`` chain into its leaves."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        yield from operands(node.left)
        yield from operands(node.right)
    else:
        yield node


def check(package: pathlib.Path) -> List[str]:
    problems: List[str] = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        inside_annotation = annotation_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Match):
                problems.append("%s:%d: match statement needs 3.10" % (path, node.lineno))
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                if id(node) in inside_annotation:
                    continue
                leaves = list(operands(node))
                names = {leaf.id for leaf in leaves if isinstance(leaf, ast.Name)}
                has_none = any(
                    isinstance(leaf, ast.Constant) and leaf.value is None for leaf in leaves
                )
                if names & TYPE_NAMES or has_none:
                    problems.append(
                        "%s:%d: runtime `|` type union needs 3.10 (%s)"
                        % (path, node.lineno, ", ".join(sorted(names)))
                    )
    return problems


def main(argv: List[str] | None = None) -> int:
    del argv
    root = pathlib.Path(__file__).resolve().parent.parent
    package = root / "src" / "granuledb"
    problems = check(package)
    if problems:
        for problem in problems:
            print(problem)
        return 1
    print("ok: Python 3.9 compatible syntax")
    return 0


if __name__ == "__main__":
    sys.exit(main())
