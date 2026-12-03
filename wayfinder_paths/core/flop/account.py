"""FLOP accounts controlled by a secp256k1 key (the chain's `Ecdsa` signature type)."""

from __future__ import annotations

from decimal import Context, Decimal, InvalidOperation, localcontext
from typing import Any

from eth_keys import keys as eth_keys
from substrateinterface.utils.ss58 import ss58_decode, ss58_encode

from wayfinder_paths.core.flop.wire import blake2_256
from wayfinder_paths.core.utils.units import _to_decimal

SS58_PREFIX = 42
FLOP_DECIMALS = 18
RAW_PER_FLOP = 10**FLOP_DECIMALS
# Balances on chain are u128.
MAX_RAW = 1 << 128
MAX_RAW_DIGITS = len(str(MAX_RAW))


def account_id_from_public_key(compressed_public_key: bytes) -> bytes:
    if len(compressed_public_key) != 33:
        raise ValueError("expected a 33-byte compressed secp256k1 public key")
    return blake2_256(compressed_public_key)


def address_from_account_id(account_id: bytes) -> str:
    return ss58_encode(account_id, SS58_PREFIX)


def account_id_from_address(address: str) -> bytes:
    return bytes.fromhex(ss58_decode(address))


def signing_digest(payload: bytes) -> bytes:
    """What the key signs for a transaction: payloads over 256 bytes are hashed first."""
    message = payload if len(payload) <= 256 else blake2_256(payload)
    return blake2_256(message)


def normalise_signature(signature: bytes) -> bytes:
    """65 bytes r || s || v with v as 0/1; Ethereum signers return 27/28."""
    if len(signature) != 65:
        raise ValueError("expected a 65-byte recoverable signature")
    v = signature[64]
    return signature[:64] + bytes([v - 27 if v >= 27 else v])


def recover_compressed_public_key(digest: bytes, signature: bytes) -> bytes:
    recoverable = eth_keys.Signature(normalise_signature(signature))
    return recoverable.recover_public_key_from_msg_hash(digest).to_compressed_bytes()


def flop_to_raw(amount: str | int | float | Decimal) -> int:
    """A FLOP amount in raw units. Refuses (ValueError) anything that is not a finite,
    non-negative amount with at most 18 decimal places."""
    try:
        value = _to_decimal(amount)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"not a FLOP amount: {amount!r}") from exc
    if not value.is_finite():
        raise ValueError(f"not a FLOP amount: {amount!r}")
    if value < 0:
        raise ValueError("FLOP amounts cannot be negative")
    if value.adjusted() >= MAX_RAW_DIGITS:
        raise ValueError("FLOP amount is too large")
    with localcontext(Context(prec=2 * MAX_RAW_DIGITS)):
        scaled = value.scaleb(FLOP_DECIMALS)
    if scaled != scaled.to_integral_value():
        raise ValueError("FLOP amounts have at most 18 decimal places")
    raw = int(scaled)
    if raw >= MAX_RAW:
        raise ValueError("FLOP amount is too large")
    return raw


def raw_to_flop(raw: int) -> str:
    sign = "-" if raw < 0 else ""
    whole, fraction = divmod(abs(raw), RAW_PER_FLOP)
    return sign + f"{whole}.{fraction:018d}".rstrip("0").rstrip(".")


def parse_uint(value: Any) -> int | None:
    """A non-negative integer given as an int or a string of ASCII digits, or None for
    anything else (bools, signs, whitespace, non-ASCII digits such as "²")."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None
