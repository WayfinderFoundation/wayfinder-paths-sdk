"""The miners Wayfinder lists for direct sessions, and the least escrow each one takes.

The list is cached in this box's FLOP state for a few minutes. A minimum comes from the
list or from a miner's own refusal of a lower escrow, which is remembered per miner.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.flop import state
from wayfinder_paths.core.flop.account import account_id_from_address, flop_to_raw

MINER_LIST_TTL_SECONDS = 300


@dataclass(frozen=True)
class ListedMiner:
    account: str
    endpoint: str
    model: str | None
    min_escrow_raw: int


def _parse(entry: Any) -> ListedMiner | None:
    if not isinstance(entry, dict):
        return None
    account, endpoint = entry.get("account"), entry.get("endpoint")
    model, minimum = entry.get("model"), entry.get("min_escrow_flop")
    if not isinstance(account, str) or not isinstance(endpoint, str):
        return None
    # Only public HTTPS endpoints: a box's loopback ports are its own services.
    if not endpoint.startswith("https://"):
        return None
    if (
        minimum is not None
        and minimum != ""
        and (isinstance(minimum, bool) or not isinstance(minimum, str | int | float))
    ):
        return None
    try:
        account_id_from_address(account)
        min_raw = flop_to_raw(minimum) if minimum is not None and minimum != "" else 0
    except (ValueError, TypeError):
        return None
    if min_raw < 0:
        return None
    return ListedMiner(
        account=account,
        endpoint=endpoint,
        model=model if isinstance(model, str) and model else None,
        min_escrow_raw=min_raw,
    )


def _from_state(rows: list[dict[str, Any]]) -> list[ListedMiner]:
    return [
        ListedMiner(
            account=row["account"],
            endpoint=row["endpoint"],
            model=row.get("model"),
            min_escrow_raw=int(row.get("min_escrow_raw") or 0),
        )
        for row in rows
    ]


async def listed_miners(now: float | None = None) -> list[ListedMiner]:
    """Wayfinder's miner list, fetched at most every MINER_LIST_TTL_SECONDS.

    A backend without the route (404) lists no miners. Any other failure keeps the last
    list fetched, if there is one, and is tried again on the next call.
    """
    current = int(now if now is not None else time.time())
    cached = state.read_state().get("miner_list") or {}
    rows = cached.get("miners") or []
    if cached and current - int(cached.get("fetched_at") or 0) < MINER_LIST_TTL_SECONDS:
        return _from_state(rows)
    try:
        body = await FLOP_CLIENT.get_miners()
        entries = body.get("miners") if isinstance(body, dict) else None
        if not isinstance(entries, list):
            raise ValueError("malformed miner list")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            return _from_state(rows)
        entries = []
    except (httpx.HTTPError, ValueError):
        return _from_state(rows)
    miners = [m for m in (_parse(e) for e in entries) if m is not None]
    state.update_state(
        miner_list={
            "fetched_at": current,
            "miners": [
                {
                    "account": m.account,
                    "endpoint": m.endpoint,
                    "model": m.model,
                    "min_escrow_raw": str(m.min_escrow_raw),
                }
                for m in miners
            ],
        }
    )
    return miners


def learned_minimum(account: str) -> int:
    """The least escrow `account` said it serves a turn for (0 if it never refused)."""
    return int(state.read_state().get("miner_minimums", {}).get(account) or 0)


def remember_minimum(account: str, raw: int) -> None:
    def change(current: dict[str, Any]) -> None:
        minimums = dict(current.get("miner_minimums", {}))
        minimums[account] = str(raw)
        current["miner_minimums"] = minimums

    state.mutate_state(change)
