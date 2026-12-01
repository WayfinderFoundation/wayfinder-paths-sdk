"""What the FLOP tools do: account, inference (a direct session from the user's own FLOP
account), sub-agent."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from wayfinder_paths.core.clients.FlopClient import FLOP_CLIENT
from wayfinder_paths.core.config import get_flop_config
from wayfinder_paths.core.flop import miner_list, recovery, state
from wayfinder_paths.core.flop.account import flop_to_raw, raw_to_flop
from wayfinder_paths.core.flop.chain import FlopChain
from wayfinder_paths.core.flop.miner import MinerRefusedError, endpoint_answers
from wayfinder_paths.core.flop.networks import FlopNetwork, UnknownFlopNetworkError
from wayfinder_paths.core.flop.networks import for_account as _network_for_account
from wayfinder_paths.core.flop.session import DirectSessionError, run_direct_session
from wayfinder_paths.core.flop.signer import BackendFlopSigner

# What one turn offers a miner whose minimum is not known. FLOP Testnet lists no prices
# on chain, and a cooperative settlement pays the miner the whole escrow, so this is the
# price offered per turn; a miner's known minimum raises it, up to the call's cap.
DIRECT_ESCROW_FLOP = "0.05"
# Sessions one call may open with miners that turn out to want a higher escrow.
MAX_MINERS_PER_CALL = 3
OWN_ACCOUNT = "own_account"


class FlopError(Exception):
    def __init__(
        self, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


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
    request_id: str | None = None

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


async def default_model() -> str:
    """The strongest model the connected account's network serves."""
    return network_for(await connected_account()).default_model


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


def spend_ceiling_raw(max_cost_flop: str | None) -> int:
    config = get_flop_config()
    per_call = flop_to_raw(config["per_call_flop"])
    ceiling = min(flop_to_raw(max_cost_flop), per_call) if max_cost_flop else per_call
    remaining_today = flop_to_raw(config["daily_flop"]) - state.spent_today()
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


async def _candidates(model: str, pinned: bool, miner: str | None) -> list[_Candidate]:
    """The miners this call may use, in order.

    Miners configured in system.flop.miners are used as given. Otherwise the call uses
    Wayfinder's miner list: the miners listing `model`, or, when the caller did not name
    a model, any listed miner with the model it serves.
    """
    configured: dict[str, str] = get_flop_config()["miners"]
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
        pool = [
            _Candidate(account, endpoint, model, miner_list.learned_minimum(account))
            for account, endpoint in chosen.items()
            if endpoint.startswith("https://")
        ]
        if not pool:
            raise FlopError(
                "flop_miner_endpoint_not_https",
                "Miner endpoints in system.flop.miners must be https:// URLs.",
            )
        return pool
    listed = await miner_list.listed_miners()
    if not listed:
        raise FlopError(
            "flop_no_miner_endpoint",
            "No FLOP miner is available: inference is a direct session with a miner "
            "from system.flop.miners or, when none is configured, from Wayfinder's "
            "miner list, which lists none right now.",
        )
    wanted = model.lower()
    serving = [m for m in listed if m.model is None or m.model.lower() == wanted]
    if not serving and not pinned:
        serving = listed
    if not serving:
        raise FlopError(
            "flop_no_miner_for_model",
            f"No miner in Wayfinder's miner list serves {model}. Leave the model unset "
            "to use a listed miner with the model it serves.",
        )
    pool = [
        _Candidate(
            m.account,
            m.endpoint,
            # The slug the miner lists, unless the caller named the model.
            m.model if m.model and not pinned else model,
            max(m.min_escrow_raw, miner_list.learned_minimum(m.account)),
        )
        for m in serving
        if not miner or m.account == miner
    ]
    if not pool:
        raise FlopError(
            "flop_unknown_miner",
            "That miner is not in Wayfinder's miner list for this model.",
        )
    return pool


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
    miner list. Each session escrows at least the miner's known minimum and never more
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
    ceiling_raw = spend_ceiling_raw(max_cost_flop)
    pool = await _candidates(model, pinned, miner)
    # Escrow in refused channels stays locked until recovery, so it comes out of an
    # explicit offer: an offer sized to the balance must not be spent twice.
    locked_raw = 0
    above_cap: list[str] = []
    not_ready: dict[str, str] = {}
    refused: dict[str, str] = {}
    chain = chain_for(account)
    try:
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
                continue
            escrow_raw = min(cap, max(base, candidate.min_escrow_raw))
            try:
                result = await _direct(
                    chain, signer, candidate, messages, max_tokens, escrow_raw
                )
            except DirectSessionError as exc:
                if exc.refusal is None or not exc.refusal.price_refused:
                    raise
                minimum = _minimum_after_refusal(exc.refusal, escrow_raw)
                miner_list.remember_minimum(candidate.account, minimum)
                refused[candidate.account] = raw_to_flop(minimum)
                locked_raw += escrow_raw
                continue
            state.record_activity(
                {k: v for k, v in result.as_dict().items() if k != "text"}
                | {"kind": "inference"}
            )
            return result
    finally:
        chain.close()
    if refused:
        raise FlopError(
            "flop_miner_refused_escrow",
            "The miners tried want more than this call escrowed; their minimums are "
            "remembered for the next call, and the refused channels' escrow comes back "
            "through the flop-faucet job.",
            {"minimum_flop": refused},
        )
    if not_ready:
        raise FlopError(
            "flop_no_ready_miner",
            "No miner can take a session right now.",
            {"skipped": not_ready},
        )
    cap_flop = raw_to_flop(
        ceiling_raw if offer_raw is None else max(0, min(ceiling_raw, offer_raw))
    )
    raise FlopError(
        "flop_miner_minimum_above_cap",
        f"Every available miner wants more than this call may escrow ({cap_flop} FLOP).",
        {"cap_flop": cap_flop, "miners": above_cap},
    )


def _minimum_after_refusal(refusal: MinerRefusedError, escrow_raw: int) -> int:
    """What a miner that refused `escrow_raw` as too low is known to want: the minimum it
    states, and in any case more than it was offered."""
    stated = refusal.min_flop_per_turn
    return max(flop_to_raw(stated) if stated else 0, escrow_raw + 1)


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
        )
    except DirectSessionError as exc:
        channel_hex = "0x" + exc.channel_id.hex()
        if exc.recovery != "refunded":
            recovery.remember_channel(
                channel_hex,
                "price_refused"
                if exc.refusal is not None and exc.refusal.price_refused
                else exc.recovery or "session_failed",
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
    if session.settlement == "posted":
        # A forced settlement releases the unspent escrow only after its challenge window.
        recovery.remember_channel(session.channel_id, "awaiting_finalize")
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
    model = model or await default_model()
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
