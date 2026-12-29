"""Bounded decimal arithmetic for both harnesses."""

import ast
import operator
from decimal import Context, Decimal, DecimalException, DivisionByZero, Subnormal, localcontext

from ..context import RunContext
from ..gateway.base import ToolResult, ToolSpec
from ..types import Risk

_MAX_LENGTH = 20_000
_MAX_NUMBERS = 2_000
_DIGITS = 100
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv}
_AGGREGATES = {"sum": sum, "min": min, "max": max}


def _integer(value: Decimal, limit: int, label: str) -> int:
    if value != value.to_integral_value() or abs(value) > limit:
        raise ValueError(f"{label} must be an integer from -{limit} to {limit}")
    return int(value)


def _arguments(node: ast.Call) -> list[ast.expr]:
    if not isinstance(node.func, ast.Name) or node.keywords:
        raise ValueError("Use only named arithmetic functions with positional arguments")
    if (node.func.id in _AGGREGATES and len(node.args) == 1
            and isinstance(node.args[0], (ast.Tuple, ast.List))):
        return node.args[0].elts
    return node.args


def _apply(node: ast.expr, values: dict[ast.expr, Decimal]) -> Decimal:
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.USub):
            return -values[node.operand]
        if isinstance(node.op, ast.UAdd):
            return values[node.operand]
    if isinstance(node, ast.BinOp):
        left, right = values[node.left], values[node.right]
        if isinstance(node.op, ast.Pow):
            exponent = _integer(right, 10, "Exponent")
            if not left and exponent < 0:
                raise DivisionByZero
            return left ** exponent
        if operation := _BINARY.get(type(node.op)):
            return operation(left, right)
    if isinstance(node, ast.Call):
        args = [values[arg] for arg in _arguments(node)]
        name = node.func.id
        if name in _AGGREGATES and args:
            return _AGGREGATES[name](args)
        if name == "abs" and len(args) == 1:
            return abs(args[0])
        if name == "round" and len(args) == 2:
            return round(args[0], _integer(args[1], _DIGITS, "Rounding places"))
        raise ValueError("Expected sum, min, max with numbers, abs(x), or round(x, n)")
    raise ValueError("Unsupported arithmetic operator")


def _evaluate(expression: str) -> dict:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("Provide an arithmetic expression as a string")
    if len(expression) > _MAX_LENGTH:
        raise ValueError(f"Expression exceeds {_MAX_LENGTH} characters")
    source = expression.strip().replace("\r\n", "\n").replace("\r", "\n")
    root = ast.parse(source, mode="eval").body
    lines = source.encode().split(b"\n")
    # Visit parents first, then evaluate in reverse to avoid Python recursion
    # on long chains of additions.
    nodes = [root]
    values = {}
    count = 0
    for node in nodes:
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            count += 1
            if count > _MAX_NUMBERS:
                raise ValueError(f"Expression exceeds {_MAX_NUMBERS} numbers")
            # AST offsets are UTF-8 bytes. Preserve digits lost by float parsing.
            literal = lines[node.lineno - 1][node.col_offset:node.end_col_offset]
            value = Decimal(literal.decode())
            if len(value.as_tuple().digits) > _DIGITS or abs(value.as_tuple().exponent) > _DIGITS:
                raise ValueError("Number exceeds decimal digit limit")
            values[node] = +value
        elif isinstance(node, ast.BinOp):
            nodes.extend((node.left, node.right))
        elif isinstance(node, ast.UnaryOp):
            nodes.append(node.operand)
        elif isinstance(node, ast.Call):
            nodes.extend(_arguments(node))
        else:
            raise ValueError("Expected decimal numbers, arithmetic operators or supported calls")
    for node in reversed(nodes):
        if node not in values:
            values[node] = _apply(node, values)
    return {"result": format(values[root], "f"), "count": count}


async def _calculate(ctx: RunContext, args: dict) -> ToolResult:
    try:
        with localcontext(Context(prec=_DIGITS, Emin=-_DIGITS, Emax=_DIGITS - 1)) as context:
            context.traps[Subnormal] = True
            return ToolResult(_evaluate(args.get("expression")))
    except ValueError as exc:
        return ToolResult(str(exc), is_error=True)
    except (SyntaxError, RecursionError, OverflowError):
        return ToolResult("Invalid or overly nested arithmetic expression", is_error=True)
    except DivisionByZero:
        return ToolResult("Division by zero", is_error=True)
    except DecimalException:
        return ToolResult("Invalid decimal operation or result exceeds digit limit", is_error=True)


class CalculateTools:
    def tools(self) -> list[ToolSpec]:
        return [ToolSpec(
            "calculate", "calculate.eval", Risk.READ,
            "Calculate locally with decimal numbers (remove thousands separators first). "
            "Use + - * / ** (integer exponents -10 to 10), parentheses, sum, min, max, "
            "abs(x), round(x, n) (ties to even). Returns a decimal string and literal count. "
            "Maximum 2000 numbers and 20000 characters.",
            {"type": "object", "properties": {"expression": {"type": "string"}},
             "required": ["expression"], "additionalProperties": False}, _calculate,
        )]
