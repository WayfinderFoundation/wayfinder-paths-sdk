"""What the FLOP tools do: account, inference (a direct session from the user's own FLOP
account), sub-agent."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import httpx

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.config import get_flop_config
from wayfinder_paths.core.flop import health, miner_list, recovery, state
from wayfinder_paths.core.flop.account import flop_to_raw, raw_to_flop
from wayfinder_paths.core.flop.chain import FlopChain
from wayfinder_paths.core.flop.miner import MinerRefusedError, endpoint_answers
from wayfinder_paths.core.flop.networks import FlopNetwork, UnknownFlopNetworkError
from wayfinder_paths.core.flop.networks import for_account as _network_for_account
from wayfinder_paths.core.flop.session import (
    ChannelOpening,
    DirectSessionError,
    run_direct_session,
)
from wayfinder_paths.core.flop.signer import BackendFlopSigner

# What one turn offers a miner whose minimum is not known. FLOP Testnet lists no prices
# on chain, and a cooperative settlement pays the miner the whole escrow, so this is the
# price offered per turn; a miner's known minimum raises it, up to the call's cap.
DIRECT_ESCROW_FLOP = "0.05"
# Sessions one call may open with miners that turn out to want a higher escrow.
MAX_MINERS_PER_CALL = 3
OWN_ACCOUNT = "own_account"
# Recovery at the start of a call is best-effort and must not hold the call up for long.
RECOVERY_BUDGET_SECONDS = 20


class FlopError(Exception):
    def __init__(
        self, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def backend_refusal(exc: httpx.HTTPStatusError) -> dict[str, Any]:
    """The Wayfinder backend's refusal as {status, code, error}: its JSON body names why
    (for example code "flop_limit_exceeded" on a 403), which the HTTP status alone does
    not. A body that is not a JSON object is reported by its status."""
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


@dataclass(frozen=True)
class Inference:
    text: str
    model: str
    paid_by: str
    prompt_tokens: int
    completion_tokens: int
    cost_flop: str | None
    channel_id: str | None = None
    miner: str | None = None
    settlement: str | None = None
    transaction: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


async def connected_account() -> dict[str, Any]:
    account = await FLOP_CLIENT.get_account()
    if not account.get("connected"):
        raise FlopError(
            "flop_not_connected",
            "No FLOP account is connected. Run flop_connect first.",
        )
    return account


def signer_for(account: dict[str, Any]) -> BackendFlopSigner:
    return BackendFlopSigner(
        bytes.fromhex(account["account_id"].removeprefix("0x")), FLOP_CLIENT
    )


def network_for(account: dict[str, Any]) -> FlopNetwork:
    try:
        return _network_for_account(account)
    except UnknownFlopNetworkError as exc:
        raise FlopError("flop_unknown_network", str(exc)) from exc


def chain_for(account: dict[str, Any]) -> FlopChain:
    # The configured RPC overrides the profile's; FlopChain still refuses a node whose
    # genesis is not the account's network.
    return FlopChain(
        rpc_url=get_flop_config()["rpc_url"] or network_for(account).rpc_url,
        expected_genesis_hash=account["genesis_hash"],
    )


def _configured_raw(config: dict[str, Any], key: str) -> int:
    try:
        return flop_to_raw(config[key])
    except ValueError as exc:
        raise FlopError(
            "flop_invalid_config",
            f"system.flop.{key} must be a non-negative FLOP amount with at most 18 "
            f"decimal places, not {config[key]!r}.",
        ) from exc


def spend_ceiling_raw(max_cost_flop: str | None) -> int:
    config = get_flop_config()
    per_call = _configured_raw(config, "per_call_flop")
    if max_cost_flop:
        try:
            ceiling = min(flop_to_raw(max_cost_flop), per_call)
        except ValueError as exc:
            raise FlopError(
                "invalid_argument",
                "max_cost_flop must be a non-negative FLOP amount with at most 18 "
                f"decimal places, not {max_cost_flop!r}.",
            ) from exc
    else:
        ceiling = per_call
    remaining_today = _configured_raw(config, "daily_flop") - state.spent_today()
    if remaining_today <= 0:
        raise FlopError(
            "flop_daily_cap_reached",
            f"This box's daily FLOP spend cap ({config['daily_flop']} FLOP) is used up.",
        )
    return min(ceiling, remaining_today)


@dataclass(frozen=True)
class _Candidate:
    account: str
    endpoint: str
    model: str
    min_escrow_raw: int


async def _offered_miners(miner: str | None) -> list[miner_list.ListedMiner]:
    """The miners this box may use: system.flop.miners when set, else Wayfinder's list."""
    configured: dict[str, dict[str, str | None]] = get_flop_config()["miners"]
    if configured:
        if miner and miner not in configured:
            raise FlopError(
                "flop_unknown_miner",
                "That miner has no endpoint in system.flop.miners.",
            )
        chosen = {miner: configured[miner]} if miner else configured
        # The session client also accepts loopback HTTP, which is for people running a
        # miner on the same host. A box never is one, and its loopback ports are its own
        # services, so only a public HTTPS endpoint is accepted here.
        offered = [
            miner_list.ListedMiner(
                account,
                entry["endpoint"] or "",
                entry["model"],
                miner_list.learned_minimum(account),
            )
            for account, entry in chosen.items()
            if (entry["endpoint"] or "").startswith("https://")
        ]
        if not offered:
            raise FlopError(
                "flop_miner_endpoint_not_https",
                "Miner endpoints in system.flop.miners must be https:// URLs.",
            )
        return offered
    listed = await miner_list.listed_miners()
    if not listed:
        raise FlopError(
            "flop_no_miner_endpoint",
            "No FLOP miner is available: inference is a direct session with a miner "
            "from system.flop.miners or, when none is configured, from Wayfinder's "
            "miner list, which lists none right now.",
        )
    offered = [
        miner_list.ListedMiner(
            m.account,
            m.endpoint,
            m.model,
            max(m.min_escrow_raw, miner_list.learned_minimum(m.account)),
        )
        for m in listed
        if not miner or m.account == miner
    ]
    if not offered:
        raise FlopError(
            "flop_unknown_miner", "That miner is not in Wayfinder's miner list."
        )
    return offered


async def _candidates(model: str, pinned: bool, miner: str | None) -> list[_Candidate]:
    """The miners this call may use, in order.

    A miner won't acknowledge a session for a model it does not serve, and its escrow
    then stays locked until the channel expires, so a session is only opened with the
    model a miner says it serves. A miner that names no model (an endpoint-only entry
    in system.flop.miners, or a listed miner without one) is used only when the caller
    named the model, at the caller's risk. Without a named model, miners serving
    `model` (the network default) come first, else any miner with the model it serves.
    """
    offered = await _offered_miners(miner)
    wanted = model.lower()
    if pinned:
        serving = [m for m in offered if m.model is None or m.model.lower() == wanted]
        if not serving:
            raise FlopError(
                "flop_no_miner_for_model",
                f"No available miner serves {model}. Leave the model unset to use a "
                "miner with the model it serves.",
            )
    else:
        known = [m for m in offered if m.model]
        if not known:
            raise FlopError(
                "flop_miner_model_unknown",
                "No available miner says which model it serves, and a session opened "
                "with a model the miner does not serve locks its escrow until the "
                "channel expires. Give each miner in system.flop.miners as "
                '{"endpoint": ..., "model": ...}, or name the model the miner serves.',
                {"miners": [m.account for m in offered]},
            )
        serving = [m for m in known if m.model.lower() == wanted] or known
    return [
        _Candidate(
            m.account,
            m.endpoint,
            # The slug the miner gives: the session checks it against the miner's own.
            m.model or model,
            m.min_escrow_raw,
        )
        for m in serving
    ]


async def _recover_first(chain: FlopChain, signer: BackendFlopSigner) -> None:
    """Close out channels earlier sessions left open, within a small time budget. Never
    stops the call: a failure here is tried again on the next call or job run."""
    if not recovery.pending_channels():
        return
    try:
        await recovery.recover_channels(
            chain, signer, time_budget_seconds=RECOVERY_BUDGET_SECONDS
        )
    except Exception:  # noqa: BLE001 - recovery is best-effort here
        pass


async def _not_ready(chain: FlopChain, candidate: _Candidate) -> str | None:
    """Why `candidate` cannot take a session now (None when it can), checked unpaid."""
    if not await chain.miner_is_active(candidate.account):
        return "miner_not_active"
    if not await endpoint_answers(candidate.endpoint):
        return "miner_unreachable"
    return None


async def infer(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    max_tokens: int = 256,
    max_cost_flop: str | None = None,
    miner: str | None = None,
    offer_raw: int | None = None,
    require_ready: bool = False,
) -> Inference:
    """One chat turn bought from a miner over a direct session, paid from the user's own
    FLOP account.

    The miner comes from system.flop.miners when that is set, else from Wayfinder's
    miner list, and is opened with the model it serves (see `_candidates`). Miners
    cooling down after a failed session are passed over unless `miner` names one;
    recently successful miners are tried first. Channels earlier sessions left open
    are closed out first, when due. Each session escrows at least the miner's known minimum and never more
    than the call's cap; a miner whose minimum is above the cap is passed over. A miner
    that refuses the escrow as too low has its minimum remembered, its channel is left
    to the recurring job's recovery, and the next miner is tried (at most
    MAX_MINERS_PER_CALL sessions per call).

    `offer_raw` escrows that amount (at most the cap) instead of the default offer.
    `require_ready` first checks, without paying, that each miner is active on chain
    and its endpoint answers.
    """
    account = await connected_account()
    pinned = model is not None
    model = model or network_for(account).default_model
    signer = signer_for(account)
    chain = chain_for(account)
    try:
        await _recover_first(chain, signer)
        return await _infer(
            chain,
            signer,
            messages,
            model=model,
            pinned=pinned,
            max_tokens=max_tokens,
            max_cost_flop=max_cost_flop,
            miner=miner,
            offer_raw=offer_raw,
            require_ready=require_ready,
        )
    finally:
        chain.close()


async def _infer(
    chain: FlopChain,
    signer: BackendFlopSigner,
    messages: list[dict[str, str]],
    *,
    model: str,
    pinned: bool,
    max_tokens: int,
    max_cost_flop: str | None,
    miner: str | None,
    offer_raw: int | None,
    require_ready: bool,
) -> Inference:
    ceiling_raw = spend_ceiling_raw(max_cost_flop)
    pool = await _candidates(model, pinned, miner)
    cooling: dict[str, int] = {}
    if not miner:
        # A miner the caller names is used whatever its record.
        pool, cooling = health.order(pool, lambda c: c.account)
        if not pool:
            raise FlopError(
                "flop_miners_cooling_down",
                "Every available miner failed a recent session and is passed over "
                "until its cooldown ends.",
                {"cooling_until": cooling},
            )
    # Escrow in refused channels stays locked until recovery, so it comes out of an
    # explicit offer: an offer sized to the balance must not be spent twice.
    locked_raw = 0
    above_cap: list[str] = []
    not_ready: dict[str, str] = {}
    refused: dict[str, str] = {}
    for candidate in pool:
        if len(refused) >= MAX_MINERS_PER_CALL:
            break
        if offer_raw is None:
            cap, base = ceiling_raw, flop_to_raw(DIRECT_ESCROW_FLOP)
        else:
            cap = base = min(ceiling_raw, offer_raw - locked_raw)
        if cap <= 0:
            break
        if candidate.min_escrow_raw > cap:
            above_cap.append(candidate.account)
            continue
        if require_ready and (reason := await _not_ready(chain, candidate)):
            not_ready[candidate.account] = reason
            if reason == "miner_unreachable":
                health.record_failure(candidate.account, health.ENDPOINT_DOWN)
            continue
        escrow_raw = min(cap, max(base, candidate.min_escrow_raw))
        try:
            result = await _direct(
                chain, signer, candidate, messages, max_tokens, escrow_raw
            )
        except DirectSessionError as exc:
            health.record_failure(candidate.account, _failure_kind(exc))
            if exc.recovery == "force_settled":
                # The miner was paid for a turn it served before refusing: this call
                # has spent (up to) its escrow, so it stops here rather than paying
                # another miner, and the spend counts against the caps.
                state.add_spend(escrow_raw)
                raise
            if exc.refusal is None or not exc.refusal.price_refused:
                raise
            minimum = _minimum_after_refusal(exc.refusal, escrow_raw)
            miner_list.remember_minimum(candidate.account, minimum)
            refused[candidate.account] = raw_to_flop(minimum)
            locked_raw += escrow_raw
            continue
        health.record_success(candidate.account)
        state.record_activity(
            {k: v for k, v in result.as_dict().items() if k != "text"}
            | {"kind": "inference"}
        )
        return result
    if refused:
        raise FlopError(
            "flop_miner_refused_escrow",
            "The miners tried want more than this call escrowed; their minimums are "
            "remembered for the next call, and the refused channels' escrow is "
            "reclaimed automatically once they expire (see flop_recover).",
            {"minimum_flop": refused},
        )
    if not_ready:
        raise FlopError(
            "flop_no_ready_miner",
            "No miner can take a session right now.",
            {"skipped": not_ready} | ({"cooling_until": cooling} if cooling else {}),
        )
    cap_flop = raw_to_flop(
        ceiling_raw if offer_raw is None else max(0, min(ceiling_raw, offer_raw))
    )
    raise FlopError(
        "flop_miner_minimum_above_cap",
        f"Every available miner wants more than this call may escrow ({cap_flop} FLOP).",
        {"cap_flop": cap_flop, "miners": above_cap},
    )


def _failure_kind(exc: DirectSessionError) -> str:
    # A miner that served a turn and then refused is paid for that turn (the session
    # force-settles); treat it as a failed session so it cools down, not as a price
    # it would accept on the next call.
    if exc.recovery == "force_settled":
        return health.SESSION_FAILED
    if exc.refusal is not None and exc.refusal.price_refused:
        return health.PRICE_REFUSED
    if exc.acknowledged is False:
        return health.NO_ACK
    return health.SESSION_FAILED


def _minimum_after_refusal(refusal: MinerRefusedError, escrow_raw: int) -> int:
    """What a miner that refused `escrow_raw` as too low is known to want: the minimum it
    states, and in any case more than it was offered."""
    try:
        stated = flop_to_raw(refusal.min_flop_per_turn or 0)
    except ValueError:  # finer than FLOP's 18 decimals: no usable minimum
        stated = 0
    return max(stated, escrow_raw + 1)


def direct_escrow_raw(ceiling_raw: int) -> int:
    """What one turn escrows with a miner of unknown minimum: the default offer, or less
    if the caps leave less. A miner's known minimum raises it, up to the caps."""
    return min(flop_to_raw(DIRECT_ESCROW_FLOP), ceiling_raw)


async def _direct(
    chain: FlopChain,
    signer: BackendFlopSigner,
    candidate: _Candidate,
    messages: list[dict[str, str]],
    max_tokens: int,
    escrow_raw: int,
) -> Inference:
    model, miner = candidate.model, candidate.account
    # Every channel id this session was told about; the predicted and the included id
    # are normally the same one.
    opened: list[str] = []

    def write_ahead(opening: ChannelOpening) -> None:
        # Recorded before the open is broadcast and again once it is included, so a
        # process that dies mid-session leaves the channel to recovery.
        opened.append(opening.channel_id)
        recovery.session_started(
            opening.channel_id,
            miner=opening.miner,
            model=opening.model,
            escrow=str(opening.escrow),
            ack_deadline=opening.ack_deadline,
        )

    try:
        session = await run_direct_session(
            chain=chain,
            signer=signer,
            miner=miner,
            model=model,
            endpoint=candidate.endpoint,
            messages=messages,
            max_flop_raw=escrow_raw,
            max_tokens=max_tokens,
            defer_price_refusal=True,
            on_open=write_ahead,
        )
    except DirectSessionError as exc:
        channel_hex = "0x" + exc.channel_id.hex()
        _forget_others(opened, keep=channel_hex)
        if exc.recovery == "refunded":
            recovery.forget_channel(channel_hex)
        else:
            recovery.remember_channel(
                channel_hex,
                exc.recovery
                or (
                    "price_refused"
                    if exc.refusal is not None and exc.refusal.price_refused
                    else "session_failed"
                ),
                miner=miner,
                escrow=str(escrow_raw),
                # A forced settlement's escrow comes back only through `finalize`,
                # which the chain allows after this block.
                challenge_end=exc.challenge_end,
            )
        state.record_activity(
            {
                "kind": "inference_failed",
                "model": model,
                "miner": miner,
                "channel_id": channel_hex,
                "recovery": exc.recovery,
                **(
                    {"miner_status": exc.refusal.status}
                    if exc.refusal is not None
                    else {}
                ),
            }
        )
        raise
    finally:
        # Whatever happened (including cancellation), no session here uses these any
        # more; a record still standing is recovery's from now on.
        for channel_hex in opened:
            recovery.session_ended(channel_hex)
    _forget_others(opened, keep=session.channel_id)
    if session.settlement == "posted":
        # A forced settlement releases the unspent escrow only after its challenge window.
        recovery.remember_channel(
            session.channel_id,
            "awaiting_finalize",
            challenge_end=session.challenge_end,
        )
    else:
        recovery.forget_channel(session.channel_id)
    state.add_spend(session.payable)
    receipt = session.receipts[0]
    return Inference(
        text=session.reply,
        model=model,
        paid_by=OWN_ACCOUNT,
        prompt_tokens=receipt.prompt_tokens or 0,
        completion_tokens=receipt.completion_tokens or 0,
        cost_flop=raw_to_flop(session.payable),
        channel_id=session.channel_id,
        miner=miner,
        settlement=session.settlement,
        transaction=session.settle_tx,
    )


def _forget_others(opened: list[str], *, keep: str) -> None:
    """Drop write-ahead records for ids the session did not end up using."""
    for channel_hex in set(opened) - {keep}:
        recovery.forget_channel(channel_hex)


WORKER_SYSTEM = (
    "You are a focused worker. Do exactly the task you are given. Be concise and "
    "concrete. If the task cannot be done from the information provided, say what is "
    "missing in one sentence. Output only the result."
)
REVIEW_SYSTEM = (
    "You are checking a draft answer against its task. If the draft is correct and "
    "complete, repeat it unchanged. Otherwise output a corrected final answer. Output "
    "only the final answer."
)


async def run_subagent(
    task: str,
    *,
    context: str | None = None,
    model: str | None = None,
    max_steps: int = 2,
    max_tokens: int = 384,
    max_cost_flop: str | None = None,
) -> dict[str, Any]:
    """A small worker that runs entirely on a FLOP model: draft, then self-review.

    FLOP's current models have short context and no tool calling, so the worker gets
    one self-contained task and each step is its own inference.
    """
    if not 1 <= max_steps <= 4:
        raise FlopError("invalid_argument", "max_steps must be between 1 and 4")
    brief = task if not context else f"{task}\n\nContext:\n{context}"
    steps: list[Inference] = []
    draft = await infer(
        [
            {"role": "system", "content": WORKER_SYSTEM},
            {"role": "user", "content": brief},
        ],
        model=model,
        max_tokens=max_tokens,
        max_cost_flop=max_cost_flop,
    )
    steps.append(draft)
    # Reviews stay on the model the draft ran on (the miner's own when none was named).
    model = draft.model
    answer = draft.text
    for _ in range(max_steps - 1):
        review = await infer(
            [
                {"role": "system", "content": REVIEW_SYSTEM},
                {
                    "role": "user",
                    "content": f"Task:\n{brief}\n\nDraft answer:\n{answer}",
                },
            ],
            model=model,
            max_tokens=max_tokens,
            max_cost_flop=max_cost_flop,
        )
        steps.append(review)
        if review.text.strip() == answer.strip():
            break
        answer = review.text
    return {
        "answer": answer,
        "model": model,
        "steps": [{k: v for k, v in s.as_dict().items() if k != "text"} for s in steps],
        "paid_by": steps[-1].paid_by,
    }
