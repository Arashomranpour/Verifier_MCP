"""Symbolic math verification with SymPy.

Lets an LLM check algebra/calculus instead of trusting its own arithmetic:
is an equation actually an identity? Does a claimed result match? What does an
expression simplify or evaluate to?
"""

from __future__ import annotations

import ast
import atexit
import builtins
import json
import queue
import re
import subprocess
import sys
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


class _Worker:
    """A persistent child process that runs SymPy, so a runaway computation can be killed.

    Talks JSON lines over its own stdin/stdout pipes (never the MCP server's stdio), which
    works the same on Windows, macOS and Linux.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()

    def _start(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._lines = queue.Queue()
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "verifier_mcp.tools._math_worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            lines, out = self._lines, self._proc.stdout

            def _pump() -> None:
                for line in out:
                    lines.put(line)
                lines.put(None)

            threading.Thread(target=_pump, daemon=True).start()
        return self._proc

    def warm_up(self) -> None:
        with self._lock:
            self._start()

    def kill(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
        self._proc = None

    def call(self, expression: str, claimed_result: str | None, timeout: float) -> dict[str, Any]:
        with self._lock:
            proc = self._start()
            try:
                proc.stdin.write(json.dumps([expression, claimed_result]) + "\n")
                proc.stdin.flush()
                line = self._lines.get(timeout=timeout)
            except queue.Empty:
                self.kill()
                return {"verified": False, "error": f"Timed out after {timeout}s"}
            except OSError:
                self.kill()
                return {"verified": False, "error": "math worker crashed"}
            if line is None:
                self.kill()
                return {"verified": False, "error": "math worker crashed (expression too large?)"}
            return json.loads(line)


_worker = _Worker()
atexit.register(_worker.kill)


def warm_up() -> None:
    """Start the SymPy worker ahead of the first call (SymPy import takes a few seconds)."""
    _worker.warm_up()


def verify_math(expression: str, claimed_result: str | None = None,
                timeout: float = _TIMEOUT) -> dict[str, Any]:
    """Verify a mathematical statement symbolically, with a hard time limit.

    SymPy runs in a separate worker process so a pathological input cannot hang the
    server: after `timeout` seconds the worker is killed and an error is returned.
    See `_verify_math` for the semantics.
    """
    try:
        parts = [expression] if claimed_result is not None else expression.split("=", 1)
        for part in [*parts, *([claimed_result] if claimed_result else [])]:
            _check_safe(part)
    except ValueError as exc:
        return {"verified": False, "error": f"ValueError: {exc}"}
    return _worker.call(expression, claimed_result, timeout)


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
