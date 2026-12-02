"""Why the FLOP account can or can't spend and claim right now, as facts for the agent.

Each fact says where it comes from: the chain, the Wayfinder backend, or this box's own
record. That matters when explaining what happened: "waiting for spend" is this box's
record of an earlier faucet refusal, not a fresh answer from the faucet, and the
backend's daily limit counts every session opening it signed, paid or not.
"""

from __future__ import annotations

from typing import Any

import httpx

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.flop import faucet, miner_list, spend, state
from wayfinder_paths.core.flop.account import raw_to_flop

# Kept free for fees by the faucet job; a session can escrow the rest.
FEE_RESERVE_RAW = 3 * 10**17  # jobs.SPEND_RESERVE_RAW


def _raw(value: Any) -> int | None:
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


async def cheapest_miner_minimum_raw() -> int | None:
    """The least escrow any listed miner takes (its stated minimum, or a higher one it
    asked for when it refused this box). None when no miner states one."""
    minimums = [
        max(m.min_escrow_raw, miner_list.learned_minimum(m.account))
        for m in await miner_list.listed_miners()
    ]
    known = [m for m in minimums if m > 0]
    return min(known) if known else None


async def diagnose(account: dict[str, Any], balance_raw: int | None) -> dict[str, Any]:
    address = account["flop_address"]
    try:
        activity = await FLOP_CLIENT.get_activity(limit=20)
    except (httpx.HTTPError, ValueError):
        activity = {}
    channels = [c for c in activity.get("channels") or [] if isinstance(c, dict)]
    claims = activity.get("faucet") or {}
    last_claim_ms = claims.get("last_claim_at")

    minimum = await cheapest_miner_minimum_raw()
    limits = account.get("limits") or {}
    daily = _raw(limits.get("daily"))
    per_call = _raw(limits.get("per_call"))
    held = _raw(account.get("spent_today"))
    daily_left = (
        max(0, daily - held) if daily is not None and held is not None else None
    )

    # What one session could escrow now: the balance after the fee reserve, within
    # what the daily limit has left and the per-call cap.
    caps = {
        "balance": max(0, balance_raw - FEE_RESERVE_RAW)
        if balance_raw is not None
        else None,
        "daily_limit_left": daily_left,
        "per_call_cap": per_call,
    }
    known = {k: v for k, v in caps.items() if v is not None}
    spendable = min(known.values()) if "balance" in known else None
    limited_by = (
        min(known, key=lambda k: (known[k], k != "balance"))
        if spendable is not None
        else None
    )

    record = state.read_state().get("faucet", {}).get(address, {})
    waiting_since = record.get("spend_required_since")
    return {
        "spendable_flop": raw_to_flop(spendable) if spendable is not None else None,
        # Which of the balance, the daily limit left or the per-call cap sets it.
        "spendable_limited_by": limited_by,
        "cheapest_miner_minimum_flop": raw_to_flop(minimum) if minimum else None,
        # A session escrowing less than the miner's minimum is never acknowledged: it
        # only costs fees and waits out its deadline.
        "can_open_session": None
        if spendable is None or minimum is None
        else spendable >= minimum,
        "account_daily_limit": {
            "limit_flop": raw_to_flop(daily) if daily is not None else None,
            "used_today_flop": raw_to_flop(held) if held is not None else None,
            "left_flop": raw_to_flop(daily_left) if daily_left is not None else None,
            "counts": "every session opening the backend signed today (UTC), "
            "including refunded ones and ones that never reached the chain; "
            "a signature refused with flop_limit_exceeded (HTTP 403) means this is "
            "used up until 00:00 UTC",
        },
        "faucet": {
            "waiting_for_spend": faucet.waiting_for_spend(address),
            "waiting_source": "this box's record of an earlier faucet refusal; "
            "while it stands the job does not ask the faucet"
            if waiting_since
            else None,
            "waiting_since": waiting_since,
            "last_refusal_recorded": record.get("last_refusal"),
            "last_grant_at": record.get("last_grant_at"),
            # From the backend: when it last signed a claim for this account, from any
            # box or the browser. No signed claim means the faucet was not asked.
            "last_claim_signed_at": int(last_claim_ms) // 1000
            if last_claim_ms
            else None,
            "claims_signed_24h": claims.get("claims_24h"),
        },
        "last_paid_session_at": spend.last_paid_at(channels),
        "box_last_spend_at": state.last_spend_at() or None,
    }
