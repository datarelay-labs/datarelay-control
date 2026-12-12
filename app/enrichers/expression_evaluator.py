"""Sandboxed calculated-expression evaluation (no eval/exec).

The expression language (field references, arithmetic, comparisons, boolean
logic, the ternary operator, ``.includes()`` and the ``concat`` / ``upper`` /
``lower`` / ``coalesce`` / ``now_utc`` functions) is evaluated by the Rust data
plane. This module keeps the control-plane API: the exception type raised for
invalid or unsupported expressions and the syntax summary shown to operators.
"""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import evaluate_calculated_expression as _native_calculated
from app.runtime.dataplane import evaluate_condition_expression as _native_condition
from app.runtime.dataplane import evaluate_operator_expression as _native_operator
from app.runtime.dataplane import expression_syntax_error as _native_expression_syntax_error

SUPPORTED_EXPRESSION_SYNTAX = (
    "field names, numbers, 'text', + - * / %, == != === !== > >= < <=, && ||, "
    "condition ? a : b, field.includes('x'), concat/upper/lower/coalesce/now_utc and {{ field }}"
)


class ExpressionEvaluationError(Exception):
    """Invalid or unsupported calculated expression."""


def _unwrap(outcome: tuple[bool, Any]) -> Any:
    ok, value = outcome
    if not ok:
        raise ExpressionEvaluationError(value)
    return value


def evaluate_operator_expression(expression: str, event: dict[str, Any]) -> Any:
    """Evaluate an operator expression (comparison/arithmetic/ternary/...) against ``event``."""

    return _unwrap(_native_operator(expression, event))


def expression_syntax_error(expression: str) -> str | None:
    """Return a readable reason when ``expression`` cannot be evaluated, else ``None``."""

    return _native_expression_syntax_error(expression)


def evaluate_condition_expression(condition: str, event: dict[str, Any]) -> bool:
    """Evaluate a Conditional-rule ``when`` clause (comparison / boolean expression)."""

    return _unwrap(_native_condition(condition, event))


def condition_syntax_error(condition: str) -> str | None:
    """Return a readable reason when a ``when`` clause cannot be evaluated, else ``None``."""

    return _native_expression_syntax_error(condition)


def evaluate_calculated_expression(expression: str, event: dict[str, Any]) -> Any:
    """Evaluate a calculated enrichment expression against ``event``."""

    return _unwrap(_native_calculated(expression, event))
