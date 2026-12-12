"""Space Race deterministic Python-subset onboard VM linter and sandbox runtime.

Implements the exact grammar, resource budgets, and runtime enforcement rules
documented in `/docs/flight-vm`:
- Entry points: ``def step(telem, mem)`` (flight) and ``def step_site(telem, mem)`` (site)
- Max source size: 24,576 UTF-8 bytes
- Op budgets: 4,000 ops/step and 12,000,000 ops/flight (flight); 2,400 ops/tick (site)
- Persistent ``mem`` budgets: 65,536 bytes (flight); 16,384 bytes (site)
- Max recursion depth: 16; max collection (list/dict) length: 256
"""

from __future__ import annotations

import ast
import copy
import json
import math
from dataclasses import dataclass
from typing import Any, Literal

MAX_SOURCE_BYTES: int = 24_576
FLIGHT_OPS_PER_STEP: int = 4_000
FLIGHT_OPS_PER_FLIGHT: int = 12_000_000
FLIGHT_MEM_BYTES: int = 65_536
SITE_OPS_PER_TICK: int = 2_400
SITE_MEM_BYTES: int = 16_384
MAX_RECURSION_DEPTH: int = 16
MAX_COLLECTION_LEN: int = 256

VMMode = Literal["flight", "site"]


def vm_clamp(x: float, lo: float, hi: float) -> float:
    """Official Space Race VM builtin ``clamp(x, lo, hi)``."""
    if lo > hi:
        lo, hi = hi, lo
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


ALLOWED_MATH_ATTRS: frozenset[str] = frozenset(
    {
        "pi",
        "e",
        "tau",
        "fabs",
        "sqrt",
        "sin",
        "cos",
        "tan",
        "asin",
        "acos",
        "atan",
        "atan2",
        "hypot",
        "exp",
        "log",
        "log10",
        "pow",
        "floor",
        "ceil",
        "radians",
        "degrees",
        "isnan",
        "isinf",
        "copysign",
        "fmod",
    }
)

ALLOWED_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "fabs",
        "sqrt",
        "sin",
        "cos",
        "tan",
        "asin",
        "acos",
        "atan",
        "atan2",
        "hypot",
        "exp",
        "log",
        "log10",
        "pow",
        "floor",
        "ceil",
        "round",
        "radians",
        "degrees",
        "clamp",
        "min",
        "max",
        "sum",
        "len",
        "int",
        "float",
        "bool",
        "isnan",
        "isinf",
        "range",
        "True",
        "False",
        "None",
    }
)

ALLOWED_CONTAINER_METHODS: frozenset[str] = frozenset(
    {
        # dict
        "get",
        "keys",
        "values",
        "items",
        "pop",
        "update",
        "clear",
        "copy",
        "setdefault",
        # list
        "append",
        "extend",
        "index",
        "count",
        "sort",
        "reverse",
        # str (read-only inspection)
        "startswith",
        "endswith",
        "lower",
        "upper",
        "strip",
    }
)

ALLOWED_BINOPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
)

ALLOWED_AUGOPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
)

ALLOWED_UNARYOPS = (
    ast.UAdd,
    ast.USub,
    ast.Not,
)

ALLOWED_CMPOPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
)

ALLOWED_BOOLOPS = (
    ast.And,
    ast.Or,
)

FORBIDDEN_NODES = (
    # Live server VM grammar has no tuples (literal or unpacking): "expected RParen, got Comma".
    ast.Tuple,
    ast.Lambda,
    ast.ClassDef,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
    ast.Await,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
    ast.Assert,
    ast.Yield,
    ast.YieldFrom,
    ast.Raise,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.Set,
    ast.JoinedStr,
    ast.FormattedValue,
    ast.NamedExpr,
    ast.Starred,
    ast.AnnAssign,
)

# Python 3.11+ syntax nodes (TryStar, Match) if present
_OPTIONAL_FORBIDDEN: list[type[ast.AST]] = []
for _attr in ("TryStar", "Match", "TypeAlias"):
    _cls = getattr(ast, _attr, None)
    if _cls is not None:
        _OPTIONAL_FORBIDDEN.append(_cls)
ALL_FORBIDDEN_NODES = FORBIDDEN_NODES + tuple(_OPTIONAL_FORBIDDEN)

ALLOWED_AST_NODES = (
    ast.Module,
    ast.Import,
    ast.alias,
    ast.FunctionDef,
    ast.arguments,
    ast.arg,
    ast.Return,
    ast.Assign,
    ast.AugAssign,
    ast.If,
    ast.While,
    ast.For,
    ast.Break,
    ast.Continue,
    ast.Pass,
    ast.Expr,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.IfExp,
    ast.Dict,
    ast.List,
    ast.Compare,
    ast.Call,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.Slice,
    ast.Name,
    ast.Load,
    ast.Store,
    *ALLOWED_BINOPS,
    *ALLOWED_UNARYOPS,
    *ALLOWED_CMPOPS,
    *ALLOWED_BOOLOPS,
)


class VmError(RuntimeError):
    """Base exception for Space Race onboard VM compilation or runtime errors."""


class VmCompileError(VmError):
    """Raised when onboard source violates Python-subset VM grammar or static limits."""

    def __init__(self, errors: list[str] | tuple[str, ...]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors))


class VmRuntimeError(VmError):
    """Raised when onboard execution violates op, memory, depth, or collection budgets."""


@dataclass(frozen=True)
class LintResult:
    """Result of static Space Race Python-subset VM validation."""

    ok: bool
    mode: VMMode
    entry_point: str
    source_bytes: int
    max_source_bytes: int
    estimated_ops: int
    max_ops_per_step: int
    max_mem_bytes: int
    max_recursion_depth: int
    max_collection_len: int
    static_call_depth: int
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _mode_limits(mode: VMMode) -> tuple[str, int, int]:
    if mode == "flight":
        return ("step", FLIGHT_OPS_PER_STEP, FLIGHT_MEM_BYTES)
    if mode == "site":
        return ("step_site", SITE_OPS_PER_TICK, SITE_MEM_BYTES)
    raise ValueError(f"Unsupported VM mode: {mode!r} (expected 'flight' or 'site')")


def _expr_op_cost(node: ast.AST) -> int:
    """Deterministic VM op weight for an AST expression subtree."""
    if isinstance(node, (ast.Constant, ast.Name)):
        return 1
    if isinstance(node, ast.UnaryOp):
        return 1 + _expr_op_cost(node.operand)
    if isinstance(node, ast.BinOp):
        return 1 + _expr_op_cost(node.left) + _expr_op_cost(node.right)
    if isinstance(node, ast.BoolOp):
        return max(1, len(node.values) - 1) + sum(_expr_op_cost(v) for v in node.values)
    if isinstance(node, ast.Compare):
        return len(node.ops) + _expr_op_cost(node.left) + sum(_expr_op_cost(c) for c in node.comparators)
    if isinstance(node, ast.IfExp):
        return 1 + _expr_op_cost(node.test) + max(_expr_op_cost(node.body), _expr_op_cost(node.orelse))
    if isinstance(node, ast.Call):
        return (
            2
            + _expr_op_cost(node.func)
            + sum(_expr_op_cost(a) for a in node.args)
            + sum(_expr_op_cost(kw.value) for kw in node.keywords)
        )
    if isinstance(node, ast.Subscript):
        return 1 + _expr_op_cost(node.value) + _expr_op_cost(node.slice)
    if isinstance(node, ast.Slice):
        cost = 1
        if node.lower is not None:
            cost += _expr_op_cost(node.lower)
        if node.upper is not None:
            cost += _expr_op_cost(node.upper)
        if node.step is not None:
            cost += _expr_op_cost(node.step)
        return cost
    if isinstance(node, ast.Attribute):
        return 1 + _expr_op_cost(node.value)
    if isinstance(node, (ast.List, ast.Tuple)):
        return 1 + sum(_expr_op_cost(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return (
            1
            + sum(_expr_op_cost(k) for k in node.keys if k is not None)
            + sum(_expr_op_cost(v) for v in node.values)
        )
    return 1


def _const_int(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _const_int(node.operand)
        return -inner if inner is not None else None
    return None


def _static_range_iters(iter_node: ast.AST) -> int | None:
    """Return exact iteration count for constant ``range(...)`` calls, else None."""
    if not (isinstance(iter_node, ast.Call) and isinstance(iter_node.func, ast.Name) and iter_node.func.id == "range"):
        return None
    vals = [_const_int(a) for a in iter_node.args]
    if any(v is None for v in vals):
        return None
    if len(vals) == 1:
        return max(0, vals[0])  # type: ignore[arg-type]
    if len(vals) == 2:
        return max(0, vals[1] - vals[0])  # type: ignore[operator]
    if len(vals) == 3 and vals[2] != 0:
        start, stop, step = vals[0], vals[1], vals[2]
        assert start is not None and stop is not None and step is not None
        if (step > 0 and start >= stop) or (step < 0 and start <= stop):
            return 0
        return (abs(stop - start) + abs(step) - 1) // abs(step)
    return None


def _stmt_local_cost(stmt: ast.stmt) -> int:
    """Single-step op cost of a statement header (not counting child bodies)."""
    if isinstance(stmt, ast.Assign):
        return 1 + len(stmt.targets) + _expr_op_cost(stmt.value)
    if isinstance(stmt, ast.AugAssign):
        return 2 + _expr_op_cost(stmt.target) + _expr_op_cost(stmt.value)
    if isinstance(stmt, ast.Return):
        return 1 + (_expr_op_cost(stmt.value) if stmt.value is not None else 0)
    if isinstance(stmt, ast.Expr):
        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            return 0  # docstring
        return _expr_op_cost(stmt.value)
    if isinstance(stmt, ast.If):
        return 1 + _expr_op_cost(stmt.test)
    if isinstance(stmt, ast.While):
        return 2 + _expr_op_cost(stmt.test)
    if isinstance(stmt, ast.For):
        return 2 + _expr_op_cost(stmt.iter)
    return 1


def _estimate_block_ops(
    stmts: list[ast.stmt],
    fn_costs: dict[str, int],
    fn_defs: dict[str, ast.FunctionDef],
    active: set[str],
) -> int:
    """Conservatively estimate single-step op count of a statement block."""
    total = 0
    for stmt in stmts:
        total += _stmt_local_cost(stmt)
        # Add cost of user helper calls within expression positions of this stmt
        for expr_node in _iter_shallow_exprs(stmt):
            for sub in ast.walk(expr_node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    callee = sub.func.id
                    if callee in fn_defs and callee not in active:
                        total += _estimate_fn_ops(callee, fn_costs, fn_defs, active)
        if isinstance(stmt, ast.If):
            b_cost = _estimate_block_ops(stmt.body, fn_costs, fn_defs, active)
            e_cost = _estimate_block_ops(stmt.orelse, fn_costs, fn_defs, active)
            total += max(b_cost, e_cost)
        elif isinstance(stmt, ast.For):
            body_cost = _estimate_block_ops(stmt.body, fn_costs, fn_defs, active)
            iters = _static_range_iters(stmt.iter)
            if iters is None:
                if isinstance(stmt.iter, (ast.List, ast.Tuple)):
                    iters = len(stmt.iter.elts)
                else:
                    iters = 4  # conservative non-constant placeholder; runtime enforces exact limit
            total += iters * max(1, body_cost)
            if stmt.orelse:
                total += _estimate_block_ops(stmt.orelse, fn_costs, fn_defs, active)
        elif isinstance(stmt, ast.While):
            body_cost = _estimate_block_ops(stmt.body, fn_costs, fn_defs, active)
            # Detect literal infinite loop `while True:` with no break/return
            is_const_true = isinstance(stmt.test, ast.Constant) and bool(stmt.test.value) is True
            has_exit = any(isinstance(n, (ast.Break, ast.Return)) for n in ast.walk(stmt))
            if is_const_true and not has_exit:
                total += FLIGHT_OPS_PER_STEP * 10
            else:
                total += 4 * max(1, body_cost)
    return total


def _iter_shallow_exprs(stmt: ast.stmt) -> list[ast.AST]:
    if isinstance(stmt, ast.Assign):
        return [stmt.value]
    if isinstance(stmt, ast.AugAssign):
        return [stmt.value]
    if isinstance(stmt, ast.Return):
        return [stmt.value] if stmt.value is not None else []
    if isinstance(stmt, ast.Expr):
        return [stmt.value]
    if isinstance(stmt, ast.If):
        return [stmt.test]
    if isinstance(stmt, ast.While):
        return [stmt.test]
    if isinstance(stmt, ast.For):
        return [stmt.iter]
    return []


def _estimate_fn_ops(
    fn_name: str,
    fn_costs: dict[str, int],
    fn_defs: dict[str, ast.FunctionDef],
    active: set[str],
) -> int:
    if fn_name in fn_costs:
        return fn_costs[fn_name]
    if fn_name in active:
        return 0
    active.add(fn_name)
    cost = 2 + _estimate_block_ops(fn_defs[fn_name].body, fn_costs, fn_defs, active)
    active.remove(fn_name)
    fn_costs[fn_name] = cost
    return cost


def _analyze_call_graph(
    entry_point: str,
    fn_defs: dict[str, ast.FunctionDef],
) -> tuple[int, list[str], list[str]]:
    """Return (max_static_call_depth, errors, warnings) across user functions."""
    edges: dict[str, set[str]] = {name: set() for name in fn_defs}
    for name, fn in fn_defs.items():
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in fn_defs:
                    edges[name].add(node.func.id)

    errors: list[str] = []
    warnings: list[str] = []
    if entry_point not in fn_defs:
        return (0, errors, warnings)

    # Check static call depth and detect cycles
    max_depth = 1
    has_cycle = False

    def dfs(curr: str, stack: list[str]) -> None:
        nonlocal max_depth, has_cycle
        depth = len(stack)
        if depth > max_depth:
            max_depth = depth
        if depth > MAX_RECURSION_DEPTH:
            return
        for nxt in sorted(edges.get(curr, ())):
            if nxt in stack:
                has_cycle = True
                # Check if recursive function lacks any conditional base-case return
                fn_node = fn_defs[nxt]
                has_if = any(isinstance(n, ast.If) for n in ast.walk(fn_node))
                if not has_if:
                    errors.append(
                        f"Line {fn_node.lineno}: unguarded recursion in '{nxt}' "
                        f"will exceed max recursion depth ({MAX_RECURSION_DEPTH})"
                    )
                else:
                    warnings.append(
                        f"Line {fn_node.lineno}: recursive call involving '{nxt}' "
                        f"(runtime max recursion depth is {MAX_RECURSION_DEPTH})"
                    )
                continue
            dfs(nxt, stack + [nxt])

    dfs(entry_point, [entry_point])
    if max_depth > MAX_RECURSION_DEPTH:
        errors.append(
            f"Static call depth {max_depth} exceeds max recursion depth {MAX_RECURSION_DEPTH}"
        )
    if has_cycle and max_depth < MAX_RECURSION_DEPTH:
        # Leave static_call_depth at measured non-cyclic depth
        pass
    return (max_depth, errors, warnings)


def lint_vm_source(source: str, mode: VMMode = "flight") -> LintResult:
    """Validate Space Race Python-subset VM source against `/docs/flight-vm`.

    Enforces:
    - UTF-8 size <= 24,576 bytes
    - Valid Python syntax and strictly whitelisted AST nodes
    - Only ``import math`` allowed (no ``from ... import`` or external modules)
    - No ``is`` / ``is not``, ``lambda``, ``class``, ``try``, ``with``, ``global``,
      ``nonlocal``, ``del``, ``assert``, ``yield``, ``//=``, ``%=``, ``**=``,
      comprehensions, f-strings, sets, or I/O builtins
    - Exact top-level entry point ``def step(telem, mem):`` (flight) or
      ``def step_site(telem, mem):`` (site)
    - Static collection literal length <= 256
    - Static call-graph recursion check (depth <= 16, unguarded recursion rejected)
    - Static op-count check (<= 4,000 flight / <= 2,400 site)
    """
    entry_point, max_ops, max_mem = _mode_limits(mode)
    raw_bytes = source.encode("utf-8")
    source_bytes = len(raw_bytes)
    errors: list[str] = []
    warnings: list[str] = []

    if source_bytes == 0:
        errors.append("Source code is empty")
    if source_bytes > MAX_SOURCE_BYTES:
        errors.append(
            f"Source exceeds {MAX_SOURCE_BYTES:,} bytes limit ({source_bytes:,} B)"
        )

    try:
        tree = ast.parse(source, filename=f"<{mode}_vm>")
    except SyntaxError as exc:
        errors.append(f"Line {exc.lineno or 1}: syntax error: {exc.msg}")
        return LintResult(
            ok=False,
            mode=mode,
            entry_point=entry_point,
            source_bytes=source_bytes,
            max_source_bytes=MAX_SOURCE_BYTES,
            estimated_ops=0,
            max_ops_per_step=max_ops,
            max_mem_bytes=max_mem,
            max_recursion_depth=MAX_RECURSION_DEPTH,
            max_collection_len=MAX_COLLECTION_LEN,
            static_call_depth=0,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    # Collect top-level functions and module-level globals/constants
    fn_defs: dict[str, ast.FunctionDef] = {}
    top_level_names: set[str] = set()
    imported_math = False

    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            fn_defs[stmt.name] = stmt
            top_level_names.add(stmt.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "math":
                    imported_math = True
                    top_level_names.add(alias.asname or "math")
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                for n in ast.walk(target):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                        top_level_names.add(n.id)

    # Verify entry point signature
    if entry_point not in fn_defs:
        errors.append(f"Missing top-level entry point: def {entry_point}(telem, mem):")
    else:
        ep = fn_defs[entry_point]
        pos_args = [a.arg for a in ep.args.args]
        if (
            len(pos_args) != 2
            or ep.args.vararg is not None
            or ep.args.kwarg is not None
            or ep.args.kwonlyargs
            or ep.args.posonlyargs
        ):
            errors.append(
                f"Line {ep.lineno}: entry point '{entry_point}' must accept exactly "
                f"two positional arguments (telem, mem)"
            )

    # Track local assigned/parameter names per function to detect disallowed calls
    fn_defined_names: dict[ast.FunctionDef, set[str]] = {}
    for fn in fn_defs.values():
        names: set[str] = set(top_level_names)
        for arg in fn.args.args:
            names.add(arg.arg)
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                names.add(sub.id)
            elif isinstance(sub, ast.FunctionDef):
                names.add(sub.name)
        fn_defined_names[fn] = names

    # Full AST walk validating strict whitelist
    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 1)

        # Explicit forbidden constructs first for crisp diagnostics
        if isinstance(node, ALL_FORBIDDEN_NODES):
            errors.append(
                f"Line {lineno}: unsupported VM syntax '{type(node).__name__}'"
            )
            continue

        if isinstance(node, ast.ImportFrom):
            errors.append(
                f"Line {lineno}: 'from ... import' not permitted; use 'import math'"
            )
            continue

        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "math":
                    errors.append(
                        f"Line {lineno}: only 'import math' is permitted (got '{alias.name}')"
                    )
                elif alias.asname is not None and alias.asname != "math":
                    errors.append(
                        f"Line {lineno}: 'import math as {alias.asname}' is not permitted; use 'import math'"
                    )
            continue

        if not isinstance(node, ALLOWED_AST_NODES):
            errors.append(
                f"Line {lineno}: unsupported AST node '{type(node).__name__}'"
            )
            continue

        if isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                errors.append(f"Line {lineno}: decorators are not supported")
            if node.args.vararg is not None or node.args.kwarg is not None:
                errors.append(f"Line {lineno}: *args/**kwargs are not supported")
            if node.args.kwonlyargs or node.args.posonlyargs:
                errors.append(f"Line {lineno}: keyword-only/positional-only args are not supported")
            if node.returns is not None:
                errors.append(f"Line {lineno}: return type annotations are not supported")
            for arg in node.args.args:
                if arg.annotation is not None:
                    errors.append(f"Line {lineno}: parameter type annotations are not supported")

        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if isinstance(op, (ast.Is, ast.IsNot)):
                    errors.append(
                        f"Line {lineno}: use == None / != None instead of is / is not"
                    )
                elif not isinstance(op, ALLOWED_CMPOPS):
                    errors.append(
                        f"Line {lineno}: unsupported comparison operator '{type(op).__name__}'"
                    )

        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.op, ALLOWED_AUGOPS):
                errors.append(
                    f"Line {lineno}: augmented operator '{type(node.op).__name__}=' is not supported"
                )

        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, ALLOWED_BINOPS):
                errors.append(
                    f"Line {lineno}: binary operator '{type(node.op).__name__}' is not supported"
                )

        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, ALLOWED_UNARYOPS):
                errors.append(
                    f"Line {lineno}: unary operator '{type(node.op).__name__}' is not supported"
                )

        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, bool, str, type(None))):
                errors.append(
                    f"Line {lineno}: unsupported constant type '{type(node.value).__name__}'"
                )

        elif isinstance(node, ast.List):
            if len(node.elts) > MAX_COLLECTION_LEN:
                errors.append(
                    f"Line {lineno}: list literal length {len(node.elts)} exceeds max {MAX_COLLECTION_LEN}"
                )

        elif isinstance(node, ast.Dict):
            if any(k is None for k in node.keys):
                errors.append(f"Line {lineno}: dict unpacking (**d) is not supported")
            if len(node.keys) > MAX_COLLECTION_LEN:
                errors.append(
                    f"Line {lineno}: dict literal length {len(node.keys)} exceeds max {MAX_COLLECTION_LEN}"
                )

        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                errors.append(
                    f"Line {lineno}: private/dunder attribute '{node.attr}' is forbidden"
                )
            elif isinstance(node.value, ast.Name) and node.value.id == "math":
                if not imported_math:
                    errors.append(
                        f"Line {lineno}: 'math' used without 'import math'"
                    )
                if node.attr not in ALLOWED_MATH_ATTRS:
                    errors.append(
                        f"Line {lineno}: unsupported math attribute 'math.{node.attr}'"
                    )
            elif node.attr not in ALLOWED_CONTAINER_METHODS:
                errors.append(
                    f"Line {lineno}: unsupported attribute/method '.{node.attr}'"
                )

        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                errors.append(
                    f"Line {lineno}: dunder identifier '{node.id}' is forbidden"
                )

        elif isinstance(node, ast.Call):
            if any(kw.arg is None for kw in node.keywords):
                errors.append(f"Line {lineno}: **kwargs call syntax is not supported")
            if isinstance(node.func, ast.Name):
                cname = node.func.id
                if cname not in ALLOWED_BUILTINS and cname not in top_level_names:
                    errors.append(
                        f"Line {lineno}: disallowed or undefined function call '{cname}()'"
                    )
            elif isinstance(node.func, ast.Attribute):
                # Attribute validity already checked above
                pass
            else:
                errors.append(f"Line {lineno}: dynamic/indirect call target is not supported")

        elif isinstance(node, ast.While):
            is_const_true = isinstance(node.test, ast.Constant) and bool(node.test.value) is True
            has_exit = any(isinstance(n, (ast.Break, ast.Return)) for n in ast.walk(node))
            if is_const_true and not has_exit:
                errors.append(
                    f"Line {lineno}: unbounded 'while True' loop without break/return"
                )

    # Check static call graph & recursion depth
    static_call_depth, cg_errors, cg_warnings = _analyze_call_graph(entry_point, fn_defs)
    errors.extend(cg_errors)
    warnings.extend(cg_warnings)

    # Static op count estimation
    estimated_ops = 0
    if entry_point in fn_defs and not any("syntax error" in e for e in errors):
        fn_costs: dict[str, int] = {}
        estimated_ops = _estimate_fn_ops(entry_point, fn_costs, fn_defs, set())
        if estimated_ops > max_ops:
            errors.append(
                f"Static op-count estimate ({estimated_ops} ops/step) exceeds "
                f"{mode} VM budget ({max_ops} ops/step)"
            )
        elif estimated_ops > int(0.80 * max_ops):
            warnings.append(
                f"Static op-count estimate ({estimated_ops}) is >80% of {mode} budget ({max_ops})"
            )

    return LintResult(
        ok=len(errors) == 0,
        mode=mode,
        entry_point=entry_point,
        source_bytes=source_bytes,
        max_source_bytes=MAX_SOURCE_BYTES,
        estimated_ops=estimated_ops,
        max_ops_per_step=max_ops,
        max_mem_bytes=max_mem,
        max_recursion_depth=MAX_RECURSION_DEPTH,
        max_collection_len=MAX_COLLECTION_LEN,
        static_call_depth=static_call_depth,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Deterministic Instrumented Sandbox Runtime (for local RK4 & site twins)
# ---------------------------------------------------------------------------


class _SafeMathModule:
    """Restricted read-only facade exposing only allowed ``math`` symbols."""

    pi = math.pi
    e = math.e
    tau = math.tau
    fabs = staticmethod(math.fabs)
    sqrt = staticmethod(math.sqrt)
    sin = staticmethod(math.sin)
    cos = staticmethod(math.cos)
    tan = staticmethod(math.tan)
    asin = staticmethod(math.asin)
    acos = staticmethod(math.acos)
    atan = staticmethod(math.atan)
    atan2 = staticmethod(math.atan2)
    hypot = staticmethod(math.hypot)
    exp = staticmethod(math.exp)
    log = staticmethod(math.log)
    log10 = staticmethod(math.log10)
    pow = staticmethod(math.pow)
    floor = staticmethod(math.floor)
    ceil = staticmethod(math.ceil)
    radians = staticmethod(math.radians)
    degrees = staticmethod(math.degrees)
    isnan = staticmethod(math.isnan)
    isinf = staticmethod(math.isinf)
    copysign = staticmethod(math.copysign)
    fmod = staticmethod(math.fmod)


_SAFE_MATH = _SafeMathModule()


def _safe_import(name: str, *_args: Any, **_kwargs: Any) -> Any:
    if name == "math":
        return _SAFE_MATH
    raise VmRuntimeError(f"Disallowed import: {name}")


def _validate_collection_sizes(obj: Any, seen: set[int] | None = None) -> None:
    if seen is None:
        seen = set()
    if isinstance(obj, (list, dict, tuple)):
        oid = id(obj)
        if oid in seen:
            raise VmRuntimeError("Cyclic collection reference detected")
        seen.add(oid)
        if isinstance(obj, (list, dict)) and len(obj) > MAX_COLLECTION_LEN:
            raise VmRuntimeError(
                f"Collection length {len(obj)} exceeds max {MAX_COLLECTION_LEN}"
            )
        if isinstance(obj, dict):
            for k, v in obj.items():
                if not isinstance(k, (str, int, float, bool)):
                    raise VmRuntimeError(f"Invalid dict key type: {type(k).__name__}")
                _validate_collection_sizes(v, seen)
        else:
            for item in obj:
                _validate_collection_sizes(item, seen)
        seen.remove(oid)


def measure_mem_bytes(mem: dict[str, Any]) -> int:
    """Measure serialized JSON byte size of persistent ``mem`` and validate structure."""
    _validate_collection_sizes(mem)
    try:
        encoded = json.dumps(mem, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise VmRuntimeError(f"mem contains non-serializable or NaN/Inf value: {exc}") from exc
    return len(encoded)


class _VMRuntimeBudget:
    """Mutable per-instance runtime budget tracker injected into compiled VM code."""

    def __init__(self, max_step_ops: int, max_total_ops: int | None) -> None:
        self.max_step_ops = max_step_ops
        self.max_total_ops = max_total_ops
        self.step_ops = 0
        self.total_ops = 0
        self.depth = 0
        self.max_depth_seen = 0

    def reset_step(self) -> None:
        self.step_ops = 0
        self.depth = 0

    def tick(self, cost: int) -> None:
        self.step_ops += cost
        self.total_ops += cost
        if self.step_ops > self.max_step_ops:
            raise VmRuntimeError(
                f"Step op budget exceeded ({self.step_ops} > {self.max_step_ops})"
            )
        if self.max_total_ops is not None and self.total_ops > self.max_total_ops:
            raise VmRuntimeError(
                f"Flight total op budget exceeded ({self.total_ops} > {self.max_total_ops})"
            )

    def enter(self) -> None:
        self.depth += 1
        if self.depth > self.max_depth_seen:
            self.max_depth_seen = self.depth
        if self.depth > MAX_RECURSION_DEPTH:
            raise VmRuntimeError(
                f"Max recursion depth exceeded ({self.depth} > {MAX_RECURSION_DEPTH})"
            )

    def exit(self) -> None:
        self.depth -= 1

    def check_seq(self, value: Any) -> Any:
        if isinstance(value, (list, dict)) and len(value) > MAX_COLLECTION_LEN:
            raise VmRuntimeError(
                f"Collection length {len(value)} exceeds max {MAX_COLLECTION_LEN}"
            )
        return value


class _VMInstrumentor(ast.NodeTransformer):
    """Instruments a validated AST with op-count, recursion-depth, and size guards."""

    def _tick_stmt(self, cost: int, lineno: int) -> ast.Expr:
        node = ast.Expr(
            value=ast.Call(
                func=ast.Name(id="__vm_tick__", ctx=ast.Load()),
                args=[ast.Constant(value=max(1, cost))],
                keywords=[],
            )
        )
        node.lineno = lineno
        node.col_offset = 0
        return node

    def _instrument_stmts(self, stmts: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for stmt in stmts:
            lineno = getattr(stmt, "lineno", 1)
            cost = _stmt_local_cost(stmt)
            visited = self.visit(stmt)
            if isinstance(visited, ast.stmt):
                if cost > 0 and not isinstance(visited, (ast.FunctionDef, ast.Import)):
                    out.append(self._tick_stmt(cost, lineno))
                out.append(visited)
                # Guard mutations to list/dict targets after Assign/Expr
                if isinstance(visited, ast.Expr) and isinstance(visited.value, ast.Call):
                    if isinstance(visited.value.func, ast.Attribute) and visited.value.func.attr in (
                        "append",
                        "extend",
                        "update",
                        "setdefault",
                    ):
                        guard = ast.Expr(
                            value=ast.Call(
                                func=ast.Name(id="__vm_check_seq__", ctx=ast.Load()),
                                args=[copy.deepcopy(visited.value.func.value)],
                                keywords=[],
                            )
                        )
                        guard.lineno = lineno
                        guard.col_offset = 0
                        out.append(guard)
                elif isinstance(visited, ast.Assign):
                    for target in visited.targets:
                        if isinstance(target, ast.Subscript):
                            guard = ast.Expr(
                                value=ast.Call(
                                    func=ast.Name(id="__vm_check_seq__", ctx=ast.Load()),
                                    args=[copy.deepcopy(target.value)],
                                    keywords=[],
                                )
                            )
                            guard.lineno = lineno
                            guard.col_offset = 0
                            out.append(guard)
        return out

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        lineno = getattr(node, "lineno", 1)
        new_body = self._instrument_stmts(node.body)
        enter_stmt = ast.Expr(
            value=ast.Call(
                func=ast.Name(id="__vm_enter__", ctx=ast.Load()),
                args=[],
                keywords=[],
            )
        )
        exit_stmt = ast.Expr(
            value=ast.Call(
                func=ast.Name(id="__vm_exit__", ctx=ast.Load()),
                args=[],
                keywords=[],
            )
        )
        wrapped = ast.Try(
            body=new_body or [ast.Pass()],
            handlers=[],
            orelse=[],
            finalbody=[exit_stmt],
        )
        node.body = [enter_stmt, wrapped]
        ast.fix_missing_locations(node)
        node.lineno = lineno
        return node

    def visit_If(self, node: ast.If) -> ast.If:
        node.test = self.visit(node.test)
        node.body = self._instrument_stmts(node.body)
        node.orelse = self._instrument_stmts(node.orelse)
        return node

    def visit_While(self, node: ast.While) -> ast.While:
        lineno = getattr(node, "lineno", 1)
        node.test = self.visit(node.test)
        iter_cost = 2 + _expr_op_cost(node.test)
        node.body = [self._tick_stmt(iter_cost, lineno)] + self._instrument_stmts(node.body)
        node.orelse = self._instrument_stmts(node.orelse)
        return node

    def visit_For(self, node: ast.For) -> ast.For:
        lineno = getattr(node, "lineno", 1)
        node.iter = self.visit(node.iter)
        node.body = [self._tick_stmt(2, lineno)] + self._instrument_stmts(node.body)
        node.orelse = self._instrument_stmts(node.orelse)
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        # Guard sequence repetition (`[0] * 300`) and concatenation (`a + b`)
        if isinstance(node.op, (ast.Mult, ast.Add)):
            return ast.Call(
                func=ast.Name(id="__vm_check_seq__", ctx=ast.Load()),
                args=[node],
                keywords=[],
            )
        return node


class VMProgram:
    """Compiled, metered Space Race Python-subset onboard program."""

    def __init__(self, source: str, mode: VMMode = "flight") -> None:
        self.mode = mode
        self.lint_result = lint_vm_source(source, mode=mode)
        if not self.lint_result.ok:
            raise VmCompileError(self.lint_result.errors)

        entry_point, max_step_ops, max_mem = _mode_limits(mode)
        self.entry_point = entry_point
        self.max_step_ops = max_step_ops
        self.max_mem_bytes = max_mem
        max_total_ops = FLIGHT_OPS_PER_FLIGHT if mode == "flight" else None
        self._budget = _VMRuntimeBudget(max_step_ops, max_total_ops)

        tree = ast.parse(source, filename=f"<{mode}_vm>")
        instrumented = _VMInstrumentor().visit(tree)
        ast.fix_missing_locations(instrumented)

        safe_builtins: dict[str, Any] = {
            "__import__": _safe_import,
            "abs": abs,
            "fabs": math.fabs,
            "sqrt": math.sqrt,
            "sin": math.sin,
            "cos": math.cos,
            "tan": math.tan,
            "asin": math.asin,
            "acos": math.acos,
            "atan": math.atan,
            "atan2": math.atan2,
            "hypot": math.hypot,
            "exp": math.exp,
            "log": math.log,
            "log10": math.log10,
            "pow": pow,
            "floor": math.floor,
            "ceil": math.ceil,
            "round": round,
            "radians": math.radians,
            "degrees": math.degrees,
            "clamp": vm_clamp,
            "min": min,
            "max": max,
            "sum": sum,
            "len": len,
            "int": int,
            "float": float,
            "bool": bool,
            "isnan": math.isnan,
            "isinf": math.isinf,
            "range": range,
            "True": True,
            "False": False,
            "None": None,
        }
        self._namespace: dict[str, Any] = {
            "__builtins__": safe_builtins,
            "__vm_tick__": self._budget.tick,
            "__vm_enter__": self._budget.enter,
            "__vm_exit__": self._budget.exit,
            "__vm_check_seq__": self._budget.check_seq,
        }
        code = compile(instrumented, filename=f"<{mode}_vm>", mode="exec")
        self._budget.reset_step()
        exec(code, self._namespace)  # noqa: S102 — strictly AST-whitelisted & sandboxed
        self._fn = self._namespace[entry_point]

        self.last_step_ops: int = 0
        self.max_step_ops_seen: int = 0
        self.max_mem_bytes_seen: int = 0

    @property
    def total_ops(self) -> int:
        return self._budget.total_ops

    @property
    def max_recursion_depth_seen(self) -> int:
        return self._budget.max_depth_seen

    def run_step(self, telem: dict[str, Any], mem: dict[str, Any]) -> dict[str, Any]:
        """Execute one deterministic step and enforce op, recursion, and mem budgets."""
        self._budget.reset_step()
        try:
            result = self._fn(telem, mem)
        except VmRuntimeError:
            raise
        except ZeroDivisionError as exc:
            raise VmRuntimeError(f"ZeroDivisionError: {exc}") from exc
        except KeyError as exc:
            raise VmRuntimeError(f"KeyError: {exc}") from exc
        except Exception as exc:
            raise VmRuntimeError(f"{type(exc).__name__}: {exc}") from exc

        self.last_step_ops = self._budget.step_ops
        if self.last_step_ops > self.max_step_ops_seen:
            self.max_step_ops_seen = self.last_step_ops

        if not isinstance(result, dict):
            raise VmRuntimeError(
                f"{self.entry_point}() must return dict, got {type(result).__name__}"
            )
        _validate_collection_sizes(result)

        mem_bytes = measure_mem_bytes(mem)
        if mem_bytes > self.max_mem_bytes_seen:
            self.max_mem_bytes_seen = mem_bytes
        if mem_bytes > self.max_mem_bytes:
            raise VmRuntimeError(
                f"Persistent mem size {mem_bytes} B exceeds {self.mode} limit {self.max_mem_bytes} B"
            )
        return result


def compile_vm_program(source: str, mode: VMMode = "flight") -> VMProgram:
    """Compile and instrument a Space Race Python-subset program for sandbox execution."""
    return VMProgram(source, mode=mode)


__all__ = [
    "ALLOWED_BUILTINS",
    "ALLOWED_MATH_ATTRS",
    "FLIGHT_MEM_BYTES",
    "FLIGHT_OPS_PER_FLIGHT",
    "FLIGHT_OPS_PER_STEP",
    "LintResult",
    "MAX_COLLECTION_LEN",
    "MAX_RECURSION_DEPTH",
    "MAX_SOURCE_BYTES",
    "SITE_MEM_BYTES",
    "SITE_OPS_PER_TICK",
    "VMMode",
    "VMProgram",
    "VmCompileError",
    "VmError",
    "VmRuntimeError",
    "compile_vm_program",
    "lint_vm_source",
    "measure_mem_bytes",
    "vm_clamp",
]
