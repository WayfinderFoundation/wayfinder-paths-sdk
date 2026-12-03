"""What the FLOP account has paid for inference, from its compute channels on chain.

The Wayfinder backend reads the account's channels from the FLOP explorer
(`FLOP_CLIENT.get_activity`). That is the account's whole history, whichever box or
tool opened each session, unlike this box's own ledger in `state`, which only knows
what this box paid.
"""

from __future__ import annotations

import math
from typing import Any

import httpx

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.flop.account import RAW_PER_FLOP, parse_uint, raw_to_flop

PAID = "PAID"
REFUNDED = "REFUNDED"
# Never spent on inference: it pays the fees of opening and closing channels and of
# recovering one. The faucet job keeps it; a session can escrow the rest.
FEE_RESERVE_RAW = 3 * RAW_PER_FLOP // 10


def _raw(value: Any) -> int:
    """A raw amount from the backend (a decimal string), or 0 when absent or garbled."""
    return parse_uint(value) or 0


def seconds_from_ms(ms: Any) -> int | None:
    """Epoch seconds from the backend's epoch milliseconds; None when absent or garbled."""
    if isinstance(ms, bool) or not isinstance(ms, int | float):
        return None
    if not (math.isfinite(ms) and ms > 0):
        return None
    return int(ms) // 1000


def _outcome(channel: dict[str, Any]) -> str:
    payment = str(channel.get("payment_status") or "").upper()
    if payment == PAID:
        return "paid"
    if payment == REFUNDED:
        return "refunded"
    status = str(channel.get("status") or "").lower()
    return status or "unknown"


def session(channel: dict[str, Any]) -> dict[str, Any]:
    """One compute channel as a session: what it cost the account and how it ended.

    A paid session costs the account its whole escrow; the miner receives
    `miner_paid_flop` of it. A refunded session cost nothing but fees.
    """
    outcome = _outcome(channel)
    escrow = _raw(channel.get("escrow"))
    return {
        "channel_id": channel.get("channel_id"),
        "model": channel.get("model_name") or channel.get("model_hash"),
        "miner": channel.get("miner"),
        "outcome": outcome,
        "escrow_flop": raw_to_flop(escrow),
        "cost_flop": raw_to_flop(escrow if outcome == "paid" else 0),
        "miner_paid_flop": raw_to_flop(_raw(channel.get("miner_paid"))),
        "opened_at": seconds_from_ms(channel.get("opened_at")),
        "ended_at": seconds_from_ms(channel.get("updated_at"))
        if outcome != "open"
        else None,
    }


def summarize(channels: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over the given channels (the most recent ones the backend returned)."""
    rows = [c for c in channels if isinstance(c, dict)]
    sessions = [session(c) for c in rows]
    paid = [s for s in sessions if s["outcome"] == "paid"]
    paid_raw = sum(_raw(c.get("escrow")) for c in rows if _outcome(c) == "paid")
    return {
        "sessions": sessions,
        "paid_sessions": len(paid),
        "refunded_sessions": sum(1 for s in sessions if s["outcome"] == "refunded"),
        "paid_flop": raw_to_flop(paid_raw),
        "last_paid_at": last_paid_at(rows),
    }


def last_paid_at(channels: list[dict[str, Any]]) -> int | None:
    """When the latest paid session settled (epoch seconds), or None if none did."""
    times = [
        seconds_from_ms(c.get("updated_at")) or seconds_from_ms(c.get("opened_at"))
        for c in channels
        if isinstance(c, dict) and _outcome(c) == "paid"
    ]
    known = [t for t in times if t]
    return max(known) if known else None


async def account_activity() -> dict[str, Any]:
    """The account's recent activity from the backend; {} when it can't say right now."""
    try:
        body = await FLOP_CLIENT.get_activity(limit=20)
    except (httpx.HTTPError, ValueError, RuntimeError):
        return {}
    return body if isinstance(body, dict) else {}


def channels_in(activity: dict[str, Any]) -> list[dict[str, Any]]:
    channels = activity.get("channels")
    if not isinstance(channels, list):
        return []
    return [c for c in channels if isinstance(c, dict)]


def last_paid_at_in(activity: dict[str, Any]) -> int | None:
    """`last_paid_at` over the channels in `activity`."""
    return last_paid_at(channels_in(activity))


async def last_paid_at_on_chain() -> int | None:
    """When the account last paid for a settled session, from any box or tool. None when
    it never has, or when the backend can't say right now (the caller then keeps what
    it knew)."""
    return last_paid_at_in(await account_activity())
