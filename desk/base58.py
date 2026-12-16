"""Minimal base58 check for public addresses and transaction signatures."""

_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_INDEX = {char: index for index, char in enumerate(_ALPHABET)}


def b58decode(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("empty")
    number = 0
    for char in value:
        try:
            digit = _INDEX[char]
        except KeyError as exc:
            raise ValueError("bad alphabet") from exc
        number = number * 58 + digit
    pad = 0
    for char in value:
        if char != "1":
            break
        pad += 1
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * pad + body


def is_pubkey(value: str) -> bool:
    try:
        return len(b58decode(value)) == 32
    except ValueError:
        return False


def is_signature(value: str) -> bool:
    try:
        return len(b58decode(value)) == 64
    except ValueError:
        return False
