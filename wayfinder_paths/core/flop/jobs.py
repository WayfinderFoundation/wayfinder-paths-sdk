"""The recurring job for this box's FLOP account: faucet grant, escrow recovery and, on
testnet, spending the balance on inference so the grants keep coming."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.clients.NotifyClient import NOTIFY_CLIENT
from wayfinder_paths.core.flop import faucet, health, recovery, service, state
from wayfinder_paths.core.flop.account import RAW_PER_FLOP
from wayfinder_paths.core.flop.chain import FlopChain
from wayfinder_paths.mcp.state.runs import runs_root
from wayfinder_paths.runner.client import RunnerControlClient
from wayfinder_paths.runner.constants import JOB_TYPE_SCRIPT
from wayfinder_paths.runner.paths import find_repo_root, get_runner_paths

FAUCET_JOB_NAME = "flop-faucet"
FAUCET_SCRIPT_NAME = "flop_faucet.py"
# The faucet itself is asked only when a grant is due (that check is local), so running
# hourly costs nothing extra there and spends a new grant soon after it arrives.
FAUCET_CHECK_INTERVAL_SECONDS = 3600
# A run may hold several sessions, each of which can wait minutes on a miner's close; the
# runner's own default timeout would kill a run mid-session.
FAUCET_JOB_TIMEOUT_SECONDS = 50 * 60
SESSION_WARNING_SECONDS = 24 * 3600
LOW_BALANCE_RAW = RAW_PER_FLOP
LOW_BALANCE_NOTICE_SECONDS = 3 * 24 * 3600
# Never spent: it pays the fees of opening and closing channels and of recovering one.
SPEND_RESERVE_RAW = 3 * RAW_PER_FLOP // 10
MAX_SPEND_SESSIONS_PER_RUN = 5
MAX_SPEND_FAILURES_IN_A_ROW = 2
# No new session starts after this much of a run, so a run ends well inside its timeout.
SPEND_RUN_SECONDS = 15 * 60
SPEND_MAX_TOKENS = 64
SPEND_PROMPTS = (
    "Name three prime numbers.",
    "Give one synonym for the word 'quick'.",
    "What is 12 times 7? Answer with the number only.",
    "Name the three primary colors of light.",
    "Spell the word 'planet' backwards.",
)
# Not session failures: nothing on chain was tried, and trying again will not help.
# The Wayfinder backend refused to sign: the account's own limits, not a passing fault,
# so the run stops instead of trying again (each try would be refused the same way).
BACKEND_SIGN_STOPS = {
    "flop_limit_exceeded": "account_daily_limit_reached",
    "flop_disabled": "flop_disabled",
    "flop_not_connected": "flop_not_connected",
    "flop_wallet_restricted": "wallet_restricted",
}


def backend_refusal(exc: httpx.HTTPStatusError) -> dict[str, Any]:
    """The backend's refusal as {status, code, error}: its JSON body names why (for
    example code "flop_limit_exceeded" on a 403), which the HTTP status alone does not."""
    try:
        body = exc.response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return {
        "status": exc.response.status_code,
        "code": str(body.get("code") or f"http_{exc.response.status_code}"),
        "error": str(body.get("error") or "")[:200],
    }


SPEND_STOPS = {
    "flop_daily_cap_reached": "daily_cap_reached",
    "flop_no_miner_endpoint": "no_miner",
    "flop_no_miner_for_model": "no_miner",
    # The job never names a model, so a miner that does not say which it serves is
    # never used: a session for a model it does not serve locks the escrow.
    "flop_miner_model_unknown": "no_miner_with_known_model",
    "flop_miners_cooling_down": "miners_cooling_down",
    "flop_miner_minimum_above_cap": "balance_below_miner_minimum",
    "flop_no_ready_miner": "no_ready_miner",
}

_FAUCET_SCRIPT = '''"""Collects the daily FLOP faucet grant for this box's FLOP account, closes out any
compute channel a session left open so its escrow comes back, and on FLOP testnet spends
the balance above a small reserve on inference, since the faucet sends the next grant
only after the last one is spent.

Written and scheduled by the Wayfinder SDK (job "flop-faucet"). Delete the job with
`wayfinder runner delete flop-faucet` to stop it.
"""

from wayfinder_paths.core.flop.jobs import run_faucet_job

run_faucet_job()
'''


async def collect_faucet_grant() -> dict[str, Any]:
    account = await FLOP_CLIENT.get_account()
    if not account.get("connected"):
        return {"granted": False, "reason": "flop_not_connected"}
    network = service.network_for(account)
    signer = service.signer_for(account)
    try:
        result = await faucet.collect_if_due(signer, network)
    except (httpx.HTTPError, ValueError, faucet.FaucetIdentityError) as exc:
        result = faucet.FaucetResult(
            granted=False, reason="faucet_unavailable", message=str(exc)[:200]
        )
    outcome: dict[str, Any] = {
        "address": account["flop_address"],
        "network": network.name,
        **result.as_dict(),
    }
    chain = service.chain_for(account)
    try:
        # Escrow left in channels by earlier sessions (including ones whose process was
        # killed mid-session) comes back before anything new is spent.
        if recovery.pending_channels():
            outcome["recovered_channels"] = await recovery.recover_channels(
                chain, signer
            )
        balance_raw = (await chain.balance(account["flop_address"])).free
        supply = await chain.inference_supply()
        outcome["testnet_miners"], outcome["testnet_models"] = supply
        outcome["spend"] = await spend_testnet_grant(
            balance_raw,
            supply,
            chain=chain,
            address=account["flop_address"],
        )
    finally:
        chain.close()
    outcome["notices"] = await send_due_notices(
        account, balance_raw, first_spend=bool(outcome["spend"].get("spent"))
    )
    return outcome


def inference_open(supply: tuple[int, int] | None) -> bool:
    """Testnet sells inference only once it has both staked miners and registered models."""
    return supply is not None and supply[0] > 0 and supply[1] > 0


async def spend_testnet_grant(
    balance_raw: int,
    supply: tuple[int, int],
    *,
    chain: FlopChain,
    address: str,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Spend the testnet balance above SPEND_RESERVE_RAW on inference.

    The testnet faucet sends the next grant only after the last one has been spent on
    inference, so each run buys small turns, each escrowing as much as the per-call cap
    and the balance allow, until the balance is below what any miner takes, the daily
    cap is reached, MAX_SPEND_SESSIONS_PER_RUN sessions ran, SPEND_RUN_SECONDS passed,
    or sessions failed MAX_SPEND_FAILURES_IN_A_ROW times in a row. A miner whose session
    failed is passed over for a cooldown (see health), so the next session goes to
    another; the outcome lists the miners passed over for that reason.
    """
    if not inference_open(supply):
        return {"spent": False, "reason": "testnet_inference_not_open"}
    started = clock()
    sessions: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    failed_in_a_row = 0
    reason = "max_sessions"
    for turn in range(MAX_SPEND_SESSIONS_PER_RUN):
        if turn and clock() - started >= SPEND_RUN_SECONDS:
            reason = "run_time_used"
            break
        budget_raw = balance_raw - SPEND_RESERVE_RAW
        if budget_raw <= 0:
            reason = "balance_at_reserve"
            break
        prompt = SPEND_PROMPTS[(len(sessions) + len(failures)) % len(SPEND_PROMPTS)]
        try:
            result = await service.infer(
                [{"role": "user", "content": prompt}],
                max_tokens=SPEND_MAX_TOKENS,
                offer_raw=budget_raw,
                require_ready=True,
            )
        except service.FlopError as exc:
            if exc.code in SPEND_STOPS:
                reason = SPEND_STOPS[exc.code]
                break
            failure: dict[str, Any] = {"reason": exc.code, "error": str(exc)[:200]}
        except httpx.HTTPStatusError as exc:
            refusal = backend_refusal(exc)
            if refusal["code"] in BACKEND_SIGN_STOPS:
                reason = BACKEND_SIGN_STOPS[refusal["code"]]
                failures.append({"reason": refusal["code"], **refusal})
                break
            failure = {"reason": refusal["code"], **refusal}
        except Exception as exc:  # noqa: BLE001 - reported, tried again next run
            failure = {"reason": type(exc).__name__, "error": str(exc)[:200]}
        else:
            failure = {}
            failed_in_a_row = 0
            sessions.append(
                {
                    "cost_flop": result.cost_flop,
                    "channel_id": result.channel_id,
                    "miner": result.miner,
                    "model": result.model,
                }
            )
        if failure:
            failures.append(failure)
            failed_in_a_row += 1
            if failed_in_a_row >= MAX_SPEND_FAILURES_IN_A_ROW:
                reason = "repeated_failures"
                break
        # Read again: a failed session may also have left escrow locked in its channel.
        # The connection sat idle through the session (minutes, at worst), so a failed
        # read is retried once on a fresh connection before the run gives up.
        try:
            balance_raw = await _fresh_balance(chain, address)
        except Exception as exc:  # noqa: BLE001 - nothing more is spent without a balance
            reason = "balance_unreadable"
            failures.append(
                {"reason": "balance_unreadable", "error": type(exc).__name__}
            )
            break
    outcome: dict[str, Any] = {
        "spent": bool(sessions),
        "reason": reason,
        "sessions": sessions,
    }
    if failures:
        outcome["failures"] = failures
    cooling = health.summary()["cooling_down"]
    if cooling:
        outcome["skipped_for_health"] = cooling
    return outcome


async def _fresh_balance(chain: FlopChain, address: str) -> int:
    try:
        return (await chain.balance(address)).free
    except Exception:  # noqa: BLE001 - a stale connection fails in more ways than one
        chain.close()
        return (await chain.balance(address)).free


async def send_due_notices(
    account: dict[str, Any],
    balance_raw: int,
    *,
    first_spend: bool = False,
    now: float | None = None,
) -> list[str]:
    """Tell the user, once, about the things only they can act on."""
    current = int(now if now is not None else time.time())
    sent = dict(state.read_state().get("notices", {}))
    due: list[tuple[str, int, str, str]] = []
    # Said only once the agent has actually bought inference: miners and models on
    # chain are not enough while no miner endpoint can be reached.
    if first_spend and not sent.get("testnet_inference"):
        due.append(
            (
                "testnet_inference",
                current,
                "Your agent is buying FLOP inference",
                "It bought its first inference on FLOP Testnet with its test FLOP. The "
                "faucet sends the next grant only after the last one is spent, so it "
                "spends new grants on inference as they arrive.",
            )
        )
    expires_at = account.get("session_expires_at")
    if (
        expires_at
        and expires_at - current < SESSION_WARNING_SECONDS
        and sent.get("session") != expires_at
    ):
        due.append(
            (
                "session",
                expires_at,
                "Your FLOP wallet session is about to expire",
                "Open Wayfinder in your browser to renew it. Until then your agent "
                "cannot sign for its FLOP account.",
            )
        )
    # A balance this box spent down itself is expected, not something to act on.
    if (
        balance_raw < LOW_BALANCE_RAW
        and current - int(sent.get("low_balance") or 0) > LOW_BALANCE_NOTICE_SECONDS
        and current - state.last_spend_at() > LOW_BALANCE_NOTICE_SECONDS
    ):
        due.append(
            (
                "low_balance",
                current,
                "Your FLOP account is low",
                "It holds less than 1 FLOP. The FLOP job asks the faucet for a grant "
                "once a day when one is due.",
            )
        )
    delivered: list[str] = []
    for kind, marker, title, message in due:
        try:
            await NOTIFY_CLIENT.notify(title, message)
        except httpx.HTTPError:
            continue
        sent[kind] = marker
        delivered.append(kind)
    if delivered:
        state.update_state(notices=sent)
    return delivered


def run_faucet_job() -> None:
    print(json.dumps(asyncio.run(collect_faucet_grant())))


def write_faucet_script() -> Path:
    root = runs_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / FAUCET_SCRIPT_NAME
    path.write_text(_FAUCET_SCRIPT)
    return path


def ensure_faucet_job() -> dict[str, Any]:
    """Schedule the faucet job with the runner daemon; safe to call repeatedly.

    A job scheduled by an earlier version, on another interval or timeout, is moved to
    the current ones.
    """
    script = write_faucet_script()
    paths = get_runner_paths(repo_root=find_repo_root())
    if not paths.sock_path.exists():
        return {
            "scheduled": False,
            "reason": "runner_not_running",
            "hint": "start it with: wayfinder runner start",
        }
    client = RunnerControlClient(sock_path=paths.sock_path)
    payload = {
        "script_path": str(script),
        "args": [],
        "timeout_seconds": FAUCET_JOB_TIMEOUT_SECONDS,
    }
    response = client.call(
        "add_job",
        {
            "name": FAUCET_JOB_NAME,
            "type": JOB_TYPE_SCRIPT,
            "payload": payload,
            "interval_seconds": FAUCET_CHECK_INTERVAL_SECONDS,
        },
    )
    if response.get("ok"):
        return {"scheduled": True, "created": True, "job": FAUCET_JOB_NAME}
    error = str(response.get("error") or "")
    if "UNIQUE" in error or "exists" in error.lower():
        return {
            "scheduled": True,
            "created": False,
            "job": FAUCET_JOB_NAME,
            **_reschedule_if_stale(client, payload),
        }
    return {"scheduled": False, "reason": "runner_error", "error": error}


def _reschedule_if_stale(
    client: RunnerControlClient, payload: dict[str, Any]
) -> dict[str, Any]:
    status = client.call("status", {})
    listed = (status.get("result") or {}).get("jobs") if status.get("ok") else None
    jobs = listed if isinstance(listed, list) else []
    current = next((j for j in jobs if j.get("name") == FAUCET_JOB_NAME), None)
    if current is None:
        return {}
    if current.get("interval_seconds") == FAUCET_CHECK_INTERVAL_SECONDS and (
        (current.get("payload") or {}).get("timeout_seconds")
        == FAUCET_JOB_TIMEOUT_SECONDS
    ):
        return {}
    # Keep whatever else the runner stored with the job (such as its notify binding).
    updated = {**(current.get("payload") or {}), **payload}
    response = client.call(
        "update_job",
        {
            "name": FAUCET_JOB_NAME,
            "payload": updated,
            "interval_seconds": FAUCET_CHECK_INTERVAL_SECONDS,
        },
    )
    if response.get("ok"):
        return {"rescheduled": True}
    return {"rescheduled": False, "error": str(response.get("error") or "")}
