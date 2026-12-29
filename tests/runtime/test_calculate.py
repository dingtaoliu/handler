import pytest

from handler.runtime.tools.calculate import CalculateTools

calculate = CalculateTools().tools()[0]


@pytest.mark.parametrize(("expression", "expected", "count"), [
    ("sum(" + ",".join(["622975.305", "236805.87"] * 50) + ")", "42989058.750", 100),
    ("0.1 + 0.2", "0.3", 2),
    ("1234567890123456.78 - 0.01", "1234567890123456.77", 2),
    ("round((1234.5 * 34 + 2113.80) / 6.65, 2)", "6629.59", 5),
    ("max([1, abs(-2)]) ** min((3, 4))", "8", 4),
])
async def test_calculate(expression, expected, count):
    result = await calculate.handler(None, {"expression": expression})
    assert not result.is_error
    assert result.content == {"result": expected, "count": count}


@pytest.mark.parametrize(("expression", "error"), [
    ("(1).__class__", "Expected decimal"),
    ("amount", "Expected decimal"),
    ("open(1)", "Expected sum"),
    ("2 ** 1000000", "Exponent"),
    ("1+" * 10000 + "1", "20000 characters"),
    ("sum(" + "1," * 2001 + ")", "2000 numbers"),
    ("1e90 ** 2", "digit limit"),
    ("1 / 0", "Division by zero"),
])
async def test_rejected_expression(expression, error):
    result = await calculate.handler(None, {"expression": expression})
    assert result.is_error
    assert error in result.content
