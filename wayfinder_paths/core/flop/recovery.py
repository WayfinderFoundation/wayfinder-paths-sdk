"""Getting escrow back from channels a session left open.

Every session records its channel here before the open is broadcast ("in_session") and
forgets it once the session has settled or refunded. A channel still recorded after
that (the miner went quiet, the process was killed or restarted mid-session, a forced
settlement is waiting out its challenge window) is closed out by `recover_channels`,
which runs at the start of each inference, in the recurring job, and from flop_recover.

The chain decides when a channel may be closed out: an unacknowledged open after its
ack deadline and lifetime, an open channel after its lifetime, a posted settlement
after its challenge window. A channel that is not due yet is left alone (a refused
call would still cost its fee) and reported with the block it waits for.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from wayfinder_paths.core.flop import state
from wayfinder_paths.core.flop.account import raw_to_flop
from wayfinder_paths.core.flop.chain import Channel, FlopChain, FlopChainError
from wayfinder_paths.core.flop.signer import FlopSigner

_RECOVERY_CALL = {
    "PendingAck": "expire_force_open",
    "Open": "timeout",
    "Settling": "finalize",
}
IN_SESSION = "in_session"
# A recorded channel the chain does not know yet may be an open still in flight (a
# transaction is mortal for 64 blocks); after this long it never will be.
UNSEEN_GRACE_SECONDS = 15 * 60
# Longer than any session runs: an in-session record this old belongs to no live session.
IN_SESSION_MAX_SECONDS = 30 * 60
# Channels read per status report; recovery itself goes through all of them.
MAX_DESCRIBED_CHANNELS = 20
# The ComputeChannel event fields that carry the escrow returned to the account:
# `refunded` (ForceOpenExpired, TimedOutRefunded, DegradedRefunded) and
# `agent_refunded` (UnrecoverableTranscriptVoided, AuditDataForfeited).
_REFUND_ATTRIBUTES = ("refunded", "agent_refunded")

# Channels whose session is running in this process right now.
_live: set[str] = set()
_recovering = False


def remember_channel(channel_id: str, reason: str, **details: Any) -> None:
    """Record (or update) a channel whose escrow may need recovering."""
    now = int(time.time())

    def change(current: dict[str, Any]) -> None:
        pending = dict(current.get("pending_channels") or {})
        entry = dict(pending.get(channel_id) or {})
        entry.setdefault("since", now)
        entry.update({k: v for k, v in details.items() if v is not None})
        entry["reason"] = reason
        if reason != IN_SESSION:
            entry.pop("pid", None)
        pending[channel_id] = entry
        current["pending_channels"] = pending

    state.mutate_state(change)


def forget_channel(channel_id: str) -> None:
    def change(current: dict[str, Any]) -> None:
        pending = dict(current.get("pending_channels") or {})
        pending.pop(channel_id, None)
        current["pending_channels"] = pending

    state.mutate_state(change)


def pending_channels() -> dict[str, Any]:
    return state.read_state().get("pending_channels", {})


def session_started(channel_id: str, **details: Any) -> None:
    """Write-ahead record for a channel a session in this process is opening."""
    _live.add(channel_id)
    remember_channel(channel_id, IN_SESSION, pid=os.getpid(), **details)


def session_ended(channel_id: str) -> None:
    """The session using `channel_id` returned or raised. Its record stays until the
    caller forgets it, and from now on recovery may close the channel out."""
    _live.discard(channel_id)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _in_use(channel_id: str, entry: dict[str, Any], now: int) -> bool:
    """Whether a running session (here or in another process on this box) owns it."""
    if entry.get("reason") != IN_SESSION:
        return False
    if channel_id in _live:
        return True
    pid = entry.get("pid")
    if not isinstance(pid, int) or pid == os.getpid():
        return False
    if now - int(entry.get("since") or 0) > IN_SESSION_MAX_SECONDS:
        return False
    return _pid_alive(pid)


def _due_after(channel: Channel, entry: dict[str, Any]) -> int | None:
    """The last block in which the chain still refuses the recovery call (any later
    block allows it), or None when not known."""
    lifetime_end = channel.opened_at + channel.max_duration
    if channel.state == "PendingAck":
        return max(int(entry.get("ack_deadline") or 0), lifetime_end)
    if channel.state == "Open":
        return lifetime_end
    if channel.state == "Settling" and entry.get("challenge_end") is not None:
        return int(entry["challenge_end"])
    return None


async def _block_seconds(chain: FlopChain) -> float | None:
    try:
        ms = await chain.constant("Babe", "ExpectedBlockTime")
    except Exception:  # noqa: BLE001 - only used for a time estimate
        return None
    return ms / 1000 if isinstance(ms, int) and ms > 0 else None


def _in_words(seconds: int | None) -> str:
    if seconds is None:
        return ""
    if seconds < 90:
        return f" (about {max(seconds, 1)} seconds)"
    if seconds < 90 * 60:
        return f" (about {round(seconds / 60)} minutes)"
    return f" (about {round(seconds / 3600, 1)} hours)"


def _reclaimed(sent: Any) -> int | None:
    for event in getattr(sent, "events", None) or []:
        if event.get("module_id") != "ComputeChannel":
            continue
        attributes = event.get("attributes") or {}
        for key in _REFUND_ATTRIBUTES:
            if attributes.get(key) is not None:
                try:
                    return int(attributes[key])
                except (TypeError, ValueError):
                    return None
    return None


async def _assess(
    chain: FlopChain,
    channel_id: str,
    entry: dict[str, Any],
    now: int,
    block_seconds: float | None,
) -> tuple[dict[str, Any], Channel | None]:
    """What can be done about one recorded channel right now, without submitting.

    `outcome` is one of: in_use, unreadable, not_on_chain_yet, gone, closed, waiting,
    due, unknown_state."""
    base: dict[str, Any] = {"channel_id": channel_id, "reason": entry.get("reason")}
    if entry.get("escrow") is not None:
        base["escrow_flop"] = raw_to_flop(int(entry["escrow"]))
    if _in_use(channel_id, entry, now):
        return base | {"outcome": "in_use"}, None
    try:
        view = await chain.channel(bytes.fromhex(channel_id.removeprefix("0x")))
    except Exception as exc:  # noqa: BLE001 - one unreadable channel must not stop the rest
        return base | {"outcome": "unreadable", "detail": str(exc)[:200]}, None
    channel = view.channel
    if channel is None:
        since = entry.get("since")
        if since is not None and now - int(since) < UNSEEN_GRACE_SECONDS:
            return base | {"outcome": "not_on_chain_yet"}, None
        return base | {"outcome": "gone"}, None
    base |= {"state": channel.state, "escrow_flop": raw_to_flop(channel.escrow)}
    if channel.state == "Closed":
        return base | {"outcome": "closed"}, channel
    if channel.state not in _RECOVERY_CALL:
        return base | {"outcome": "unknown_state"}, channel
    due_after = _due_after(channel, entry)
    if due_after is not None and view.block <= due_after:
        waiting = base | {"outcome": "waiting", "recoverable_at_block": due_after + 1}
        if block_seconds:
            waiting["recoverable_in_seconds"] = int(
                (due_after + 1 - view.block) * block_seconds
            )
        return waiting, channel
    return base | {"outcome": "due"}, channel


async def recover_channels(
    chain: FlopChain,
    signer: FlopSigner,
    *,
    time_budget_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Try the one recovery call each recorded channel's state allows, when it is due.

    Idempotent: a channel that is closed or no longer on chain is forgotten, one that is
    not due (or owned by a running session) stays recorded, and a refused call leaves it
    for the next run. With `time_budget_seconds`, no further channel is started once
    that much time has passed. Each outcome carries `message`, a plain-words summary.
    One recovery runs at a time in a process; a second caller gets [] meanwhile.
    """
    global _recovering
    if _recovering:
        return []
    _recovering = True
    try:
        return await _recover(chain, signer, time_budget_seconds, clock)
    finally:
        _recovering = False


async def _recover(
    chain: FlopChain,
    signer: FlopSigner,
    time_budget_seconds: float | None,
    clock: Callable[[], float],
) -> list[dict[str, Any]]:
    started = clock()
    pending = pending_channels()
    if not pending:
        return []
    now = int(time.time())
    block_seconds = await _block_seconds(chain)
    outcomes: list[dict[str, Any]] = []
    for channel_id, entry in pending.items():
        if time_budget_seconds is not None and clock() - started >= time_budget_seconds:
            outcome: dict[str, Any] = {
                "channel_id": channel_id,
                "reason": entry.get("reason"),
                "outcome": "deferred",
            }
        else:
            outcome, channel = await _assess(
                chain, channel_id, entry, now, block_seconds
            )
            if outcome["outcome"] in ("closed", "gone"):
                forget_channel(channel_id)
            elif outcome["outcome"] == "due" and channel is not None:
                outcome |= await _close_out(chain, signer, channel_id, channel.state)
        outcome["message"] = _message(outcome)
        outcomes.append(outcome)
    return outcomes


async def _close_out(
    chain: FlopChain, signer: FlopSigner, channel_id: str, channel_state: str
) -> dict[str, Any]:
    call = _RECOVERY_CALL[channel_state]
    try:
        sent = await chain.submit(
            "ComputeChannel", call, {"channel_id": channel_id}, signer
        )
    except FlopChainError as exc:
        return {"outcome": "not_yet", "detail": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001 - tried again on the next run
        return {"outcome": "error", "detail": str(exc)[:200]}
    forget_channel(channel_id)
    done: dict[str, Any] = {"outcome": call, "transaction": sent.extrinsic_hash}
    reclaimed = _reclaimed(sent)
    if reclaimed is not None:
        done["reclaimed_flop"] = raw_to_flop(reclaimed)
    state.record_activity(
        {"kind": "channel_recovered", "channel_id": channel_id, "call": call}
        | (
            {"reclaimed_flop": done["reclaimed_flop"]}
            if "reclaimed_flop" in done
            else {}
        )
    )
    return done


async def describe_channels(chain: FlopChain) -> dict[str, Any]:
    """The escrow sitting in recorded channels and when each comes back (read only)."""
    pending = pending_channels()
    if not pending:
        return {"total_flop": "0", "channels": []}
    now = int(time.time())
    block_seconds = await _block_seconds(chain)
    channels: list[dict[str, Any]] = []
    locked_raw = 0
    for channel_id, entry in list(pending.items())[:MAX_DESCRIBED_CHANNELS]:
        outcome, channel = await _assess(chain, channel_id, entry, now, block_seconds)
        if channel is not None:
            if channel.state != "Closed":
                locked_raw += channel.escrow
        elif outcome["outcome"] in ("in_use", "unreadable", "not_on_chain_yet"):
            locked_raw += int(entry.get("escrow") or 0)
        outcome["message"] = _message(outcome)
        channels.append(outcome)
    described: dict[str, Any] = {
        "total_flop": raw_to_flop(locked_raw),
        "channels": channels,
    }
    if len(pending) > MAX_DESCRIBED_CHANNELS:
        described["not_shown"] = len(pending) - MAX_DESCRIBED_CHANNELS
    return described


def _message(outcome: dict[str, Any]) -> str:
    escrow = outcome.get("escrow_flop")
    amount = f"{escrow} FLOP" if escrow is not None else "Its escrow"
    kind = outcome["outcome"]
    if kind in _RECOVERY_CALL.values():
        reclaimed = outcome.get("reclaimed_flop")
        got = f"{reclaimed} FLOP" if reclaimed is not None else "the unspent escrow"
        return f"Reclaimed {got} ({kind})."
    if kind == "waiting":
        return (
            f"{amount} is locked until block {outcome['recoverable_at_block']}"
            f"{_in_words(outcome.get('recoverable_in_seconds'))}; it is reclaimed "
            "automatically after that."
        )
    return {
        "due": f"{amount} can be reclaimed now; flop_recover does it.",
        "in_use": f"{amount} is held by a session that is still running.",
        "closed": "Closed on chain; nothing left to reclaim.",
        "gone": "Not on chain; nothing is locked.",
        "not_on_chain_yet": "Its open is not on chain (yet); checked again next run.",
        "not_yet": "The chain refused the recovery call for now; tried again next run.",
        "deferred": "Not checked this time (time budget used); checked next run.",
        "unreadable": "Could not read the channel; checked again next run.",
        "unknown_state": f"In state {outcome.get('state')}; checked again next run.",
    }.get(kind, "Recovery failed; tried again next run.")
