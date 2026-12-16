"""Exact SOL amounts. Floats are refused so a cap cannot drift upward."""

from decimal import Decimal, ROUND_DOWN

from desk.errors import ConfigError

LAMPORT = Decimal("0.000000001")
_RATIO = Decimal("0.00000001")


def D(value: object, *, name: str = "amount") -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ConfigError(f"{name} is missing")
    if isinstance(value, float):
        raise ConfigError(f"{name} must be a string, not a float")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value)
        except Exception as exc:
            raise ConfigError(f"{name} is not a decimal") from exc
    raise ConfigError(f"{name} has an unsupported type")


def q9(value: Decimal) -> Decimal:
    return value.quantize(LAMPORT, rounding=ROUND_DOWN)


def q8(value: Decimal) -> Decimal:
    return value.quantize(_RATIO, rounding=ROUND_DOWN)


def dec_str(value: Decimal) -> str:
    return format(value, "f")
