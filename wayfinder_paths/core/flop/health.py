"""How each miner has served this box, kept in its FLOP state.

A miner that did not acknowledge a session, or whose session failed after it did, is
passed over for a cooldown that grows with each such failure in a row (6 h, 12 h, then
24 h) and resets on its next success. Candidates are tried miners with a recent success
first, then miners not tried yet, then the rest. A price refusal only teaches the
miner's minimum (see miner_list), and an endpoint that does not answer before a session
is only counted.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from wayfinder_paths.core.flop import state

NO_ACK = "no_ack"
SESSION_FAILED = "session_failed"
PRICE_REFUSED = "price_refused"
ENDPOINT_DOWN = "endpoint_down"
FAILURE_KINDS = (NO_ACK, SESSION_FAILED, PRICE_REFUSED, ENDPOINT_DOWN)
COOLING_KINDS = frozenset({NO_ACK, SESSION_FAILED})
BASE_COOLDOWN_SECONDS = 6 * 3600
MAX_COOLDOWN_SECONDS = 24 * 3600
RECENT_SUCCESS_SECONDS = 3 * 24 * 3600
MAX_TRACKED_MINERS = 100

T = TypeVar("T")


def _now(now: float | None) -> int:
    return int(now if now is not None else time.time())


def _records() -> dict[str, Any]:
    return state.read_state().get("miner_health") or {}


def _update(account: str, change: Callable[[dict[str, Any]], None]) -> None:
    def apply(current: dict[str, Any]) -> None:
        records = dict(current.get("miner_health") or {})
        record = dict(records.get(account) or {})
        change(record)
        records[account] = record
        if len(records) > MAX_TRACKED_MINERS:
            # Forget the miners heard from least recently.
            keep = sorted(records, key=lambda a: int(records[a].get("last_at") or 0))[
                -MAX_TRACKED_MINERS:
            ]
            records = {a: records[a] for a in keep}
        current["miner_health"] = records

    state.mutate_state(apply)


def record_success(account: str, now: float | None = None) -> None:
    at = _now(now)

    def change(record: dict[str, Any]) -> None:
        record["successes"] = int(record.get("successes") or 0) + 1
        record["last_success_at"] = record["last_at"] = at
        record["failures_in_a_row"] = 0
        record.pop("cooldown_until", None)

    _update(account, change)


def record_failure(account: str, kind: str, now: float | None = None) -> None:
    if kind not in FAILURE_KINDS:
        raise ValueError(f"unknown miner failure kind {kind!r}")
    at = _now(now)

    def change(record: dict[str, Any]) -> None:
        failures = dict(record.get("failures") or {})
        failures[kind] = int(failures.get(kind) or 0) + 1
        record["failures"] = failures
        record["last_failure"] = kind
        record["last_failure_at"] = record["last_at"] = at
        if kind in COOLING_KINDS:
            streak = int(record.get("failures_in_a_row") or 0) + 1
            record["failures_in_a_row"] = streak
            record["cooldown_until"] = at + min(
                BASE_COOLDOWN_SECONDS * 2 ** (streak - 1), MAX_COOLDOWN_SECONDS
            )

    _update(account, change)


def cooling_until(account: str, now: float | None = None) -> int | None:
    """When `account`'s cooldown ends, or None when it may be used now."""
    until = int((_records().get(account) or {}).get("cooldown_until") or 0)
    return until if until > _now(now) else None


def _tier(record: dict[str, Any] | None, now: int) -> int:
    if not record:
        return 1
    succeeded = int(record.get("last_success_at") or 0)
    failed = int(record.get("last_failure_at") or 0)
    if succeeded and now - succeeded <= RECENT_SUCCESS_SECONDS and succeeded >= failed:
        return 0
    return 2


def order(
    candidates: Iterable[T],
    account_of: Callable[[T], str],
    now: float | None = None,
) -> tuple[list[T], dict[str, int]]:
    """`candidates` without the cooling-down ones, best first, and the cooling-down
    ones (account -> cooldown end). The order within a tier is kept."""
    at = _now(now)
    records = _records()
    usable: list[T] = []
    cooling: dict[str, int] = {}
    for candidate in candidates:
        account = account_of(candidate)
        until = int((records.get(account) or {}).get("cooldown_until") or 0)
        if until > at:
            cooling[account] = until
        else:
            usable.append(candidate)
    usable.sort(key=lambda c: _tier(records.get(account_of(c)), at))
    return usable, cooling


def summary(now: float | None = None) -> dict[str, Any]:
    """Counts across the miners this box has used, and the ones cooling down now."""
    at = _now(now)
    records = _records()
    failures = dict.fromkeys(FAILURE_KINDS, 0)
    cooling: list[dict[str, Any]] = []
    for account, record in records.items():
        for kind, count in (record.get("failures") or {}).items():
            failures[kind] = failures.get(kind, 0) + int(count)
        until = int(record.get("cooldown_until") or 0)
        if until > at:
            cooling.append(
                {
                    "miner": account,
                    "until": until,
                    "last_failure": record.get("last_failure"),
                    "failures_in_a_row": int(record.get("failures_in_a_row") or 0),
                }
            )
    return {
        "miners_tracked": len(records),
        "with_recent_success": sum(1 for r in records.values() if _tier(r, at) == 0),
        "successes": sum(int(r.get("successes") or 0) for r in records.values()),
        "failures": failures,
        "cooling_down": sorted(cooling, key=lambda c: c["until"]),
    }
