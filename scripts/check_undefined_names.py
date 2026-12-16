#!/usr/bin/env python3
"""Zero-dependency Python syntax & AST undefined-name (NameError) checker."""

from __future__ import annotations

import ast
import builtins
import py_compile
import sys
from pathlib import Path

BUILTINS = set(dir(builtins)) | {
    "__file__",
    "__name__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
    "__cached__",
    "__loader__",
    "__builtins__",
    "__path__",
}

SKIP_DIRS = {"__pycache__", ".venv", "venv", ".git", "node_modules"}

_MATCH_AS = getattr(ast, "MatchAs", None)
_MATCH_STAR = getattr(ast, "MatchStar", None)
_MATCH_MAPPING = getattr(ast, "MatchMapping", None)
_COMP_TYPES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _has_future_annotations(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            if any(alias.name == "annotations" for alias in node.names):
                return True
    return False


def _has_star_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                return True
    return False


def _collect_defs(nodes: list[ast.AST], target_scope: set[str] | None = None) -> set[str]:
    names: set[str] = set()

    def walk(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return
        if isinstance(node, (ast.Lambda, *_COMP_TYPES)):
            if target_scope is not None:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.NamedExpr):
                        target_scope.add(sub.target.id)
            return
        if isinstance(node, ast.NamedExpr):
            if target_scope is not None:
                target_scope.add(node.target.id)
            else:
                names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif _MATCH_AS and isinstance(node, _MATCH_AS) and node.name:
            names.add(node.name)
        elif _MATCH_STAR and isinstance(node, _MATCH_STAR) and node.name:
            names.add(node.name)
        elif _MATCH_MAPPING and isinstance(node, _MATCH_MAPPING) and node.rest:
            names.add(node.rest)

        for child in ast.iter_child_nodes(node):
            walk(child)

    for n in nodes:
        walk(n)
    return names


def find_undefined_names(path: Path) -> list[tuple[int, str]]:
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    if _has_star_import(tree):
        return []

    future_annotations = _has_future_annotations(tree)
    issues: list[tuple[int, str]] = []

    def visit_func(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        outer_stack: list[set[str]],
        body_stack: list[set[str]],
    ) -> None:
        for dec in node.decorator_list:
            visit(dec, outer_stack)
        for default in node.args.defaults:
            visit(default, outer_stack)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                visit(kw_default, outer_stack)
        if not future_annotations:
            for arg in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ):
                if arg.annotation is not None:
                    visit(arg.annotation, outer_stack)
            if node.args.vararg and node.args.vararg.annotation is not None:
                visit(node.args.vararg.annotation, outer_stack)
            if node.args.kwarg and node.args.kwarg.annotation is not None:
                visit(node.args.kwarg.annotation, outer_stack)
            if node.returns is not None:
                visit(node.returns, outer_stack)

        arg_names = {
            a.arg
            for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        if node.args.vararg:
            arg_names.add(node.args.vararg.arg)
        if node.args.kwarg:
            arg_names.add(node.args.kwarg.arg)

        local = arg_names | _collect_defs(node.body)
        _collect_defs(node.body, target_scope=local)
        next_stack = [*body_stack, local]
        for stmt in node.body:
            visit(stmt, next_stack)

    def visit(node: ast.AST, scope_stack: list[set[str]]) -> None:
        if isinstance(node, ast.Module):
            mod_scope = BUILTINS | _collect_defs(node.body)
            _collect_defs(node.body, target_scope=mod_scope)
            next_stack = [*scope_stack, mod_scope]
            for stmt in node.body:
                visit(stmt, next_stack)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visit_func(node, scope_stack, scope_stack)
        elif isinstance(node, ast.ClassDef):
            for base in node.bases:
                visit(base, scope_stack)
            for kw in node.keywords:
                visit(kw.value, scope_stack)
            for dec in node.decorator_list:
                visit(dec, scope_stack)
            cls_defs = _collect_defs(node.body)
            _collect_defs(node.body, target_scope=cls_defs)
            cls_stack = [*scope_stack, cls_defs]
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit_func(stmt, cls_stack, scope_stack)
                else:
                    visit(stmt, cls_stack)
        elif isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                visit(default, scope_stack)
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    visit(kw_default, scope_stack)
            arg_names = {
                a.arg
                for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            }
            if node.args.vararg:
                arg_names.add(node.args.vararg.arg)
            if node.args.kwarg:
                arg_names.add(node.args.kwarg.arg)
            visit(node.body, [*scope_stack, arg_names])
        elif isinstance(node, _COMP_TYPES):
            comp_names: set[str] = set()
            comp_stack = [*scope_stack, comp_names]
            for idx, gen in enumerate(node.generators):
                visit(gen.iter, scope_stack if idx == 0 else comp_stack)
                comp_names |= _collect_defs([gen.target])
                for if_clause in gen.ifs:
                    visit(if_clause, comp_stack)
            if isinstance(node, ast.DictComp):
                visit(node.key, comp_stack)
                visit(node.value, comp_stack)
            else:
                visit(node.elt, comp_stack)
        elif isinstance(node, ast.AnnAssign) and future_annotations:
            if node.value is not None:
                visit(node.value, scope_stack)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if not any(node.id in scope for scope in scope_stack):
                issues.append((node.lineno, node.id))
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, scope_stack)

    visit(tree, [])
    return issues


def _collect_py_files(raw_args: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_args:
        p = Path(raw)
        if p.is_file() and p.suffix == ".py":
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)
        elif p.is_dir():
            for py_file in sorted(p.rglob("*.py")):
                if any(part in SKIP_DIRS for part in py_file.parts):
                    continue
                rp = py_file.resolve()
                if rp not in seen:
                    seen.add(rp)
                    files.append(py_file)
    return files


def main(argv: list[str]) -> int:
    if not argv:
        print("Usage: check_undefined_names.py <file_or_dir> [...]", file=sys.stderr)
        return 1

    files = _collect_py_files(argv)
    if not files:
        print("No .py files matched.", file=sys.stderr)
        return 1

    total_errors = 0
    for path in files:
        try:
            py_compile.compile(str(path), doraise=True)
        except (py_compile.PyCompileError, SyntaxError) as exc:
            lineno = getattr(exc, "lineno", None) or getattr(getattr(exc, "exc_value", None), "lineno", 1) or 1
            print(f"{path}:{lineno}: syntax error: {exc}")
            total_errors += 1
            continue

        for lineno, name in find_undefined_names(path):
            print(f"{path}:{lineno}: undefined name '{name}'")
            total_errors += 1

    if total_errors == 0:
        print(f"OK: checked {len(files)} file(s), 0 issues")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
