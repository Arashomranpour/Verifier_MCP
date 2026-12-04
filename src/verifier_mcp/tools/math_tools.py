"""Symbolic math verification with SymPy.

Lets an LLM check algebra/calculus instead of trusting its own arithmetic:
is an equation actually an identity? Does a claimed result match? What does an
expression simplify or evaluate to?
"""

from __future__ import annotations

import ast
import atexit
import builtins
import concurrent.futures as cf
import multiprocessing as mp
import re
import threading
from typing import Any

import sympy as sp
from sympy.parsing.sympy_parser import parse_expr

_MAX_LEN = 2000
# Python builtins that SymPy does not re-export (eval, exec, open, getattr, ...) are blocked.
_BLOCKED_NAMES = {n for n in dir(builtins) if not hasattr(sp, n)}
_ALLOWED_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Load, ast.Constant,
    ast.Tuple, ast.keyword, ast.Compare, ast.operator, ast.unaryop, ast.cmpop,
)


def _check_safe(expr: str) -> None:
    """Reject anything that is not a plain math expression.

    SymPy's parse_expr ultimately calls eval(), so untrusted input must be screened first:
    no attribute access, subscripts, lambdas, strings, dunder names or dangerous builtins.
    """
    if len(expr) > _MAX_LEN:
        raise ValueError(f"expression longer than {_MAX_LEN} characters")
    if "__" in expr:
        raise ValueError("double underscores are not allowed")
    # SymPy accepts `n!` (factorial); strip it so Python's parser can check the rest.
    candidate = re.sub(r"!(?!=)", "", expr)
    try:
        tree = ast.parse(candidate.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid expression: {exc.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(f"disallowed syntax: {type(node).__name__}")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float, complex)):
            raise ValueError("only numeric literals are allowed")
        if isinstance(node, ast.Name) and (node.id.startswith("_") or node.id in _BLOCKED_NAMES):
            raise ValueError(f"name not allowed: {node.id}")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            exp = _const_value(node.right)
            if exp is not None and abs(exp) > _MAX_EXPONENT:
                raise ValueError(f"exponent larger than {_MAX_EXPONENT}")
        if isinstance(node, ast.Call) and not isinstance(node.func, ast.Name):
            raise ValueError("only direct function calls like sin(x) are allowed")


def _const_value(node: ast.AST) -> float | None:
    """Cheaply estimate a purely numeric subtree (so `9**9**9` is caught before SymPy)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _const_value(node.operand)
        return None if v is None else (-v if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp):
        a, b = _const_value(node.left), _const_value(node.right)
        if a is None or b is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Pow):
                return float("inf") if abs(b) > _MAX_EXPONENT else float(abs(a) ** b)
        except (OverflowError, ZeroDivisionError, ValueError):
            return float("inf")
    return None


def _parse(expr: str):
    _check_safe(expr)
    # No implicit multiplication surprises; standard transformations only.
    return parse_expr(expr, evaluate=True)


_TIMEOUT = 10.0
_MAX_EXPONENT = 10_000
_pool: cf.ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()


def _get_pool() -> cf.ProcessPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = cf.ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))
        return _pool


def _reset_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            for proc in list(getattr(_pool, "_processes", {}).values()):
                proc.kill()
            _pool.shutdown(wait=False, cancel_futures=True)
            _pool = None


atexit.register(_reset_pool)


def verify_math(expression: str, claimed_result: str | None = None,
                timeout: float = _TIMEOUT) -> dict[str, Any]:
    """Verify a mathematical statement symbolically, with a hard time limit.

    SymPy runs in a separate worker process so a pathological input (e.g. ``9**9**9``)
    cannot hang the server: after `timeout` seconds the worker is killed and an error
    is returned. See `_verify_math` for the semantics.
    """
    try:
        parts = [expression] if claimed_result is not None else expression.split("=", 1)
        for part in [*parts, *([claimed_result] if claimed_result else [])]:
            _check_safe(part)
    except ValueError as exc:
        return {"verified": False, "error": f"ValueError: {exc}"}
    try:
        return _get_pool().submit(_verify_math, expression, claimed_result).result(timeout=timeout)
    except cf.TimeoutError:
        _reset_pool()
        return {"verified": False, "error": f"Timed out after {timeout}s"}
    except cf.process.BrokenProcessPool:
        _reset_pool()
        return {"verified": False, "error": "worker crashed (expression too large?)"}


def _verify_math(expression: str, claimed_result: str | None = None) -> dict[str, Any]:
    """Verify a mathematical statement symbolically.

    - If `expression` contains '=', check whether the two sides are equal (an identity).
    - Else if `claimed_result` is given, check whether expression == claimed_result.
    - Else just simplify/evaluate the expression.

    Returns {verified, simplified, numeric, detail}. `verified` is None when there is
    nothing to prove (plain simplification).
    """
    try:
        if "=" in expression and claimed_result is None:
            lhs_s, rhs_s = expression.split("=", 1)
            lhs, rhs = _parse(lhs_s), _parse(rhs_s)
            diff = sp.simplify(lhs - rhs)
            verified = diff == 0
            return {
                "verified": bool(verified),
                "simplified": str(sp.simplify(lhs)),
                "numeric": _num(lhs if verified else diff),
                "detail": "sides are equal" if verified
                else f"not equal; lhs - rhs simplifies to {diff}",
            }

        expr = _parse(expression)
        if claimed_result is not None:
            claimed = _parse(claimed_result)
            diff = sp.simplify(expr - claimed)
            verified = diff == 0
            return {
                "verified": bool(verified),
                "simplified": str(sp.simplify(expr)),
                "numeric": _num(expr),
                "detail": f"expression equals {claimed_result}" if verified
                else f"expression simplifies to {sp.simplify(expr)}, not {claimed_result}",
            }

        simp = sp.simplify(expr)
        return {
            "verified": None,
            "simplified": str(simp),
            "numeric": _num(simp),
            "detail": "simplified (nothing to verify)",
        }
    except Exception as exc:  # noqa: BLE001 - report parse/eval errors to the caller
        return {"verified": False, "error": f"{type(exc).__name__}: {exc}"}


def _num(expr) -> float | None:
    try:
        val = sp.N(expr)
        return float(val) if val.is_number else None
    except (TypeError, ValueError):
        return None
