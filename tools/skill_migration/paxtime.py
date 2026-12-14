"""Signed-total nanosecond mtime encoding for PAX records (§1.9, no floats).

The PAX ``mtime`` record encodes the SIGNED TOTAL nanoseconds as a standard
PAX decimal-seconds value: the magnitude is split into whole seconds S and
nine fractional digits F from abs(ns) (ns = S*1e9 + F), and the record is
written as the SIGN, then "S.NNNNNNNNN" with nine fractional digits,
trailing zeros kept.

Examples: -1 ns => "-0.000000001"; -1,000,000,001 ns => "-1.000000001";
positive values carry no sign. Parsing reconstructs the signed total ns by
INTEGER ARITHMETIC ONLY (sign * (S * 1_000_000_000 + F)); no float anywhere.
"""

from __future__ import annotations

_NS_DIGITS = 9
_NS_SCALE = 1_000_000_000


def encode_mtime_ns(ns: int) -> str:
    """Encode a signed nanosecond count as a canonical PAX mtime string."""
    if not isinstance(ns, int) or isinstance(ns, bool):
        raise TypeError(f"mtime_ns must be int, got {type(ns).__name__}")
    if ns < 0:
        sign = "-"
        mag = -ns
    else:
        sign = ""
        mag = ns
    s, f = divmod(mag, _NS_SCALE)
    if f < 0 or f >= _NS_SCALE:  # defensive; divmod guarantees this
        raise AssertionError("unreachable")
    if len(str(f)) > _NS_DIGITS:  # defensive
        raise AssertionError("unreachable")
    return f"{sign}{s}.{f:0{_NS_DIGITS}d}"


def decode_mtime_ns(text: str) -> int:
    """Decode a canonical PAX mtime string back to signed total ns.

    Integer arithmetic only; raises ValueError on any non-canonical shape
    (missing nine fractional digits, plus sign, exponent, whitespace...).
    """
    if not isinstance(text, str):
        raise TypeError(f"mtime text must be str, got {type(text).__name__}")
    s = text
    sign = 1
    if s.startswith("-"):
        sign = -1
        s = s[1:]
    elif s.startswith("+"):
        raise ValueError("canonical encoding never emits '+'")
    if "." not in s:
        raise ValueError(f"missing fractional part: {text!r}")
    whole, _, frac = s.partition(".")
    _ASCII = "0123456789"
    if not all(c in _ASCII for c in whole) or not all(c in _ASCII for c in frac):
        raise ValueError(f"non-canonical digits: {text!r}")
    if len(frac) != _NS_DIGITS:
        raise ValueError(f"fraction must be exactly {_NS_DIGITS} digits: {text!r}")
    total = int(whole) * _NS_SCALE + int(frac)
    if whole.startswith("0") and len(whole) > 1:
        raise ValueError(f"leading zero in seconds: {text!r}")
    if sign == -1 and total == 0:
        raise ValueError(f"negative zero is non-canonical: {text!r}")
    return sign * total


def roundtrip_mtime_ns(ns: int) -> int:
    """encode -> decode round trip (used by the preflight witness)."""
    return decode_mtime_ns(encode_mtime_ns(ns))
