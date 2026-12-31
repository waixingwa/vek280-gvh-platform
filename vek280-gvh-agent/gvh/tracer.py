"""Function-level execution tracer and AST safety/scope auditor for GVH.

Implements two core Growing Harness mechanisms:
1. :class:`FunctionTracer` — uses ``sys.setprofile`` to record the call DAG and
   per-function timings inside the living ``stimulus_harness.py`` file, giving
   the evolver exact blame attribution instead of dumping the whole file.
2. :func:`audit_harness_source` — AST static verifier enforcing:
   - valid Python syntax & intact ``propose_stimuli(frontier, history, budget, llm, tools)`` entry signature,
   - no implicit mutable module-level global state (GH v2 Proposition 4),
   - safe pure-computation import & builtin whitelist (no shell/file/network escapes),
   - bounded local edit scope while **explicitly allowing function deletion** (GH v2 code melting).
"""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field
import os
import sys
import time
from typing import Any, Callable, Collection, Mapping

from .types import AuditReport


ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "__future__",
        "collections",
        "dataclasses",
        "functools",
        "gvh",
        "gvh.types",
        "hashlib",
        "itertools",
        "json",
        "math",
        "random",
        "re",
        "string",
        "struct",
        "textwrap",
        "typing",
    }
)

FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)

MUTABLE_CONSTRUCTOR_NAMES: frozenset[str] = frozenset(
    {
        "bytearray",
        "Counter",
        "defaultdict",
        "deque",
        "dict",
        "list",
        "OrderedDict",
        "set",
    }
)

REQUIRED_ENTRY_NAME = "propose_stimuli"
REQUIRED_ENTRY_PARAMS = ("frontier", "history", "budget", "llm", "tools")


@dataclass(frozen=True)
class TraceResult:
    """Function-level call graph captured during one ``propose_stimuli`` call."""

    called_functions: tuple[str, ...]
    call_edges: tuple[tuple[str, str], ...]
    call_counts: dict[str, int]
    durations_ms: dict[str, float]


class FunctionTracer:
    """Captures function-level call DAGs confined to a specific harness file."""

    def __init__(self, target_filename: str) -> None:
        self.target_filename = os.path.normcase(os.path.abspath(target_filename))
        self._stack: list[tuple[str, float]] = []
        self._called: list[str] = []
        self._called_set: set[str] = set()
        self._edges: set[tuple[str, str]] = set()
        self._counts: dict[str, int] = defaultdict(int)
        self._durations_ms: dict[str, float] = defaultdict(float)

    def _matches(self, filename: str) -> bool:
        if not filename:
            return False
        if filename == self.target_filename:
            return True
        return os.path.normcase(os.path.abspath(filename)) == self.target_filename

    def _profile(self, frame: Any, event: str, _arg: Any) -> None:
        if event not in ("call", "return"):
            return
        code = frame.f_code
        if not self._matches(code.co_filename):
            return
        fname = code.co_name
        if fname.startswith("<"):
            return
        now = time.perf_counter()
        if event == "call":
            if self._stack:
                self._edges.add((self._stack[-1][0], fname))
            self._stack.append((fname, now))
            self._counts[fname] += 1
            if fname not in self._called_set:
                self._called_set.add(fname)
                self._called.append(fname)
        elif event == "return":
            if self._stack and self._stack[-1][0] == fname:
                _, t0 = self._stack.pop()
                self._durations_ms[fname] += (now - t0) * 1000.0

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, TraceResult]:
        prev = sys.getprofile()
        sys.setprofile(self._profile)
        try:
            result = fn(*args, **kwargs)
        finally:
            sys.setprofile(prev)
        trace = TraceResult(
            called_functions=tuple(self._called),
            call_edges=tuple(sorted(self._edges)),
            call_counts=dict(self._counts),
            durations_ms={k: round(v, 3) for k, v in self._durations_ms.items()},
        )
        return result, trace


# ---------------------------------------------------------------------------
# AST extraction & static safety/scope auditing
# ---------------------------------------------------------------------------

def extract_top_level_functions(source: str) -> dict[str, ast.FunctionDef]:
    """Return mapping of top-level function names to their AST nodes."""
    tree = ast.parse(source)
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }


def extract_function_source_map(source: str) -> dict[str, str]:
    """Return mapping of top-level function names to exact source snippets."""
    tree = ast.parse(source)
    lines = source.splitlines()
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
            end = node.end_lineno or node.lineno
            out[node.name] = "\n".join(lines[start:end])
    return out


def _canonical_func_dump(node: ast.FunctionDef) -> str:
    """Canonical AST dump ignoring leading docstring-only edits."""
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    clone = ast.FunctionDef(
        name=node.name,
        args=node.args,
        body=body,
        decorator_list=node.decorator_list,
        returns=node.returns,
        type_comment=node.type_comment,
    )
    return ast.dump(clone, include_attributes=False)


def _is_immutable_top_level_expr(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub, ast.Invert)):
        return _is_immutable_top_level_expr(expr.operand)
    if isinstance(expr, ast.BinOp):
        return _is_immutable_top_level_expr(expr.left) and _is_immutable_top_level_expr(expr.right)
    if isinstance(expr, ast.Tuple):
        return all(_is_immutable_top_level_expr(e) for e in expr.elts)
    if isinstance(expr, ast.Name):
        return True
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in {"tuple", "frozenset"}:
            return all(_is_immutable_top_level_expr(a) for a in expr.args)
        if isinstance(expr.func, ast.Attribute) and isinstance(expr.func.value, ast.Name):
            if expr.func.value.id == "re" and expr.func.attr == "compile":
                return True
    return False


def _is_mutable_expr(expr: ast.AST) -> bool:
    if isinstance(expr, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in MUTABLE_CONSTRUCTOR_NAMES:
            return True
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in MUTABLE_CONSTRUCTOR_NAMES:
            return True
    return not _is_immutable_top_level_expr(expr)


def count_nonempty_loc(source: str) -> int:
    return sum(1 for ln in source.splitlines() if ln.strip() and not ln.strip().startswith("#"))


def audit_harness_source(
    old_source: str,
    new_source: str,
    *,
    allowed_edit_funcs: Collection[str] | None = None,
    max_modified_funcs: int = 4,
    max_added_funcs: int = 4,
    allow_delete: bool = True,
) -> AuditReport:
    """Audit candidate ``stimulus_harness.py`` source for safety, hygiene, and scope."""
    errors: list[str] = []
    loc_before = count_nonempty_loc(old_source)
    loc_after = count_nonempty_loc(new_source)

    try:
        old_tree = ast.parse(old_source)
    except SyntaxError as exc:
        return AuditReport(ok=False, errors=(f"old harness syntax error: {exc}",), loc_before=loc_before, loc_after=loc_after)

    try:
        new_tree = ast.parse(new_source)
    except SyntaxError as exc:
        return AuditReport(
            ok=False,
            errors=(f"candidate syntax error at line {exc.lineno}: {exc.msg}",),
            loc_before=loc_before,
            loc_after=loc_after,
        )

    # 1. Check required entry point and parameter signature
    new_funcs = {n.name: n for n in new_tree.body if isinstance(n, ast.FunctionDef)}
    old_funcs = {n.name: n for n in old_tree.body if isinstance(n, ast.FunctionDef)}

    if REQUIRED_ENTRY_NAME not in new_funcs:
        errors.append(f"missing required entry function {REQUIRED_ENTRY_NAME!r}")
    else:
        entry = new_funcs[REQUIRED_ENTRY_NAME]
        arg_names = [a.arg for a in entry.args.args]
        if len(arg_names) < len(REQUIRED_ENTRY_PARAMS) or tuple(arg_names[:5]) != REQUIRED_ENTRY_PARAMS:
            errors.append(
                f"{REQUIRED_ENTRY_NAME} signature must start with {REQUIRED_ENTRY_PARAMS}, got {tuple(arg_names)}"
            )

    # 2. Check imports, forbidden calls, mutable module-level globals, and private-attr peeking
    for stmt in new_tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                root = alias.name
                if root not in ALLOWED_IMPORTS:
                    errors.append(f"disallowed import: {root!r}")
        elif isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            if stmt.level != 0:
                errors.append("relative imports are disallowed in living harness")
            elif mod not in ALLOWED_IMPORTS:
                errors.append(f"disallowed from-import: {mod!r}")
        elif isinstance(stmt, ast.Assign):
            if _is_mutable_expr(stmt.value):
                names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                errors.append(
                    f"implicit mutable module-level state forbidden (GH v2 Prop. 4): {names or '<expr>'}"
                )
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None and _is_mutable_expr(stmt.value):
                tname = stmt.target.id if isinstance(stmt.target, ast.Name) else "<expr>"
                errors.append(f"implicit mutable module-level state forbidden (GH v2 Prop. 4): {tname}")

    for node in ast.walk(new_tree):
        if isinstance(node, ast.Global):
            errors.append(f"global statement forbidden (GH v2 Prop. 4): {list(node.names)}")
        elif isinstance(node, ast.AsyncFunctionDef):
            errors.append(f"async function disallowed in harness: {node.name}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALL_NAMES:
                errors.append(f"forbidden builtin call: {node.func.id}()")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_CALL_NAMES:
                is_re_compile = (
                    node.func.attr == "compile"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "re"
                )
                if not is_re_compile:
                    errors.append(f"forbidden method/attr call: .{node.func.attr}()")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                if node.attr not in {"__name__"}:
                    errors.append(f"dunder attribute access disallowed: .{node.attr}")

    # 3. Compute function-level structural diff
    added = sorted(name for name in new_funcs if name not in old_funcs)
    deleted = sorted(name for name in old_funcs if name not in new_funcs)
    modified = sorted(
        name
        for name in new_funcs
        if name in old_funcs and _canonical_func_dump(new_funcs[name]) != _canonical_func_dump(old_funcs[name])
    )

    if deleted and not allow_delete:
        errors.append(f"function deletion disabled by policy: {deleted}")
    if REQUIRED_ENTRY_NAME in deleted:
        errors.append(f"cannot delete entry function {REQUIRED_ENTRY_NAME!r}")

    if len(modified) > max_modified_funcs:
        errors.append(f"modified {len(modified)} functions exceeds edit budget {max_modified_funcs}: {modified}")
    if len(added) > max_added_funcs:
        errors.append(f"added {len(added)} functions exceeds add budget {max_added_funcs}: {added}")

    if allowed_edit_funcs is not None:
        allowed_set = set(allowed_edit_funcs) | {REQUIRED_ENTRY_NAME}
        out_of_scope = [f for f in modified if f not in allowed_set]
        if out_of_scope:
            errors.append(
                f"out-of-scope edits to untraced functions {out_of_scope} (allowed: {sorted(allowed_set)})"
            )

    return AuditReport(
        ok=(len(errors) == 0),
        errors=tuple(errors),
        added_functions=tuple(added),
        modified_functions=tuple(modified),
        deleted_functions=tuple(deleted),
        loc_before=loc_before,
        loc_after=loc_after,
    )
