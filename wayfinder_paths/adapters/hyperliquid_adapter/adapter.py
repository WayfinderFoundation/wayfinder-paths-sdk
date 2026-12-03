from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from decimal import ROUND_DOWN, Decimal, getcontext
from typing import Any, Literal

from aiocache import Cache
from eth_utils import to_checksum_address
from hyperliquid.exchange import get_timestamp_ms
from hyperliquid.utils.signing import (
    BUILDER_FEE_SIGN_TYPES,
    SPOT_TRANSFER_SIGN_TYPES,
    USER_SET_ABSTRACTION_SIGN_TYPES,
    WITHDRAW_SIGN_TYPES,
    OrderType,
    OrderWire,
    float_to_usd_int,
    float_to_wire,
    get_l1_action_payload,
    order_type_to_wire,
    order_wires_to_order_action,
    user_signed_payload,
)
from hyperliquid.utils.types import OUTCOME_ASSET_OFFSET, Abstraction, BuilderInfo
from loguru import logger

from wayfinder_paths.adapters.hyperliquid_adapter.info import get_info, get_perp_dexes
from wayfinder_paths.adapters.hyperliquid_adapter.utils import spot_index_from_asset_id
from wayfinder_paths.core.adapters.BaseAdapter import BaseAdapter
from wayfinder_paths.core.clients.HyperliquidInfoClient import HYPERLIQUID_INFO_CLIENT
from wayfinder_paths.core.clients.HyperliquidQuicknodeInfoClient import (
    HYPERLIQUID_QUICKNODE_INFO_CLIENT,
)
from wayfinder_paths.core.constants import ZERO_ADDRESS
from wayfinder_paths.core.constants.contracts import (
    HYPERCORE_SENTINEL_ADDRESS,
    HYPERLIQUID_BRIDGE,
)
from wayfinder_paths.core.constants.hyperliquid import (
    DEFAULT_HYPERLIQUID_BUILDER_FEE_TENTHS_BP,
    HYPE_FEE_WALLET,
)
from wayfinder_paths.core.utils.tokens import build_send_transaction
from wayfinder_paths.core.utils.transaction import send_transaction

ARBITRUM_CHAIN_ID = "0xa4b1"
MAINNET = "Mainnet"

# HIP-4 outcome encoding (HL docs):
#   asset id   = OUTCOME_ASSET_OFFSET + 10*outcome + side
#   book coin  = "#<encoding>"   (l2Book / trades / allMids)
#   token coin = "+<encoding>"   (spotClearinghouseState balances)
# `side` is the index into `outcomeMeta.outcomes[].sideSpecs`. Today HL
# ships sideSpecs=[Yes, No] for the binary daily, so 0=YES and 1=NO —
# but multi-outcome contracts may reorder, so always read sideSpecs[side].name
# instead of hardcoding a YES/NO convention.
# Collateral: outcomes settle in USDC.


def _spot_token_by_index(tokens: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    # Spot universe pairs reference tokens by their `index` field, which stops
    # matching array position once tokens are delisted and gaps appear. Indexing
    # positionally silently drops every high-index token, so map by `index`.
    return {t["index"]: t for t in tokens if "index" in t}


def outcome_encoding(outcome_id: int, side: int) -> int:
    return 10 * outcome_id + side


def decode_outcome_encoding(encoding: int) -> tuple[int, int]:
    """Inverse of `outcome_encoding`: split into (outcome_id, side)."""
    return encoding // 10, encoding % 10


def outcome_asset_id(outcome_id: int, side: int) -> int:
    return OUTCOME_ASSET_OFFSET + outcome_encoding(outcome_id, side)


def outcome_book_coin(outcome_id: int, side: int) -> str:
    return f"#{outcome_encoding(outcome_id, side)}"


def outcome_token_coin(outcome_id: int, side: int) -> str:
    return f"+{outcome_encoding(outcome_id, side)}"


def _outcome_sides(
    outcome: dict[str, Any], descriptions: list[str]
) -> list[dict[str, Any]]:
    outcome_id = int(outcome["outcome"])
    return [
        {
            "name": side["name"],
            "asset_name": outcome_book_coin(outcome_id, idx),
            "description": descriptions[idx],
        }
        for idx, side in enumerate(outcome["sideSpecs"])
    ]


def _bucket_named_side_descriptions(
    spec: dict[str, Any], bucket_index: int
) -> list[str]:
    """[Yes, No] for one named bucket. bucket_index runs over N+1 buckets
    defined by N priceThresholds: < t0, [t0, t1), ..., >= t_last."""
    thresholds = spec["priceThresholds"]
    underlying, expiry = spec["underlying"], spec["expiry"]
    if bucket_index == 0:
        yes, no = f"{underlying} < {thresholds[0]}", f"{underlying} >= {thresholds[0]}"
    elif bucket_index == len(thresholds):
        yes, no = (
            f"{underlying} >= {thresholds[-1]}",
            f"{underlying} < {thresholds[-1]}",
        )
    else:
        lo, hi = thresholds[bucket_index - 1], thresholds[bucket_index]
        yes = f"{lo} <= {underlying} < {hi}"
        no = f"{underlying} < {lo} or {underlying} >= {hi}"
    return [f"{yes} at {expiry}", f"{no} at {expiry}"]


def parse_outcome_description(desc: str) -> dict[str, Any]:
    """Decode the pipe-encoded outcome/question description, e.g.
    "class:priceBinary|underlying:BTC|expiry:20260503-0600|targetPrice:78213|period:1d"
    "class:priceBucket|underlying:BTC|expiry:20260509-0600|priceThresholds:77991,81174|period:1d"
    "index:0"  (per-outcome stub: bucket index within the parent question)
    """
    out: dict[str, Any] = {}
    for part in (desc or "").split("|"):
        idx = part.find(":")
        if idx < 0:
            continue
        key, value = part[:idx], part[idx + 1 :]
        if key == "class":
            out["class"] = value
        elif key == "underlying":
            out["underlying"] = value
        elif key == "targetPrice":
            out["targetPrice"] = float(value)
        elif key == "priceThresholds":
            out["priceThresholds"] = [float(v) for v in value.split(",") if v]
        elif key == "period":
            out["period"] = value
        elif key == "index":
            out["index"] = int(value)
        elif key == "expiry":
            # "YYYYMMDD-HHMM" UTC → ISO-8601
            out["expiry"] = (
                f"{value[0:4]}-{value[4:6]}-{value[6:8]}T"
                f"{value[9:11]}:{value[11:13]}:00Z"
            )
    return out


USER_DECLINED_ERROR = {
    "status": "err",
    "error": "User declined transaction. Please try again..",
}


class HyperliquidAdapter(BaseAdapter):
    adapter_type = "HYPERLIQUID"

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        sign_callback: Callable[[dict], Awaitable[bytes]] | None = None,
        sign_typed_data_callback: Callable[[dict | str], Awaitable[str]] | None = None,
        wallet_address: str | None = None,
    ) -> None:
        super().__init__("hyperliquid_adapter", config)

        self._cache = Cache(Cache.MEMORY)
        self.wallet_address = to_checksum_address(
            wallet_address
            or ((config or {}).get("strategy_wallet") or {}).get("address")
            or ((config or {}).get("main_wallet") or {}).get("address")
            or ZERO_ADDRESS
        )

        self.sign_callback: Callable[..., Awaitable[Any]] | None = sign_callback
        self._sign_typed_data_callback: Callable[..., Awaitable[Any]] | None = (
            sign_typed_data_callback
        )

    async def _post_across_dexes(
        self,
        payload: dict[str, Any],
        aggregator: Callable[[list[Any]], Any],
        *,
        post_fn: Callable[..., Awaitable[Any]] | None = None,
        max_retries: int = 3,
    ) -> Any:
        _post = post_fn or HYPERLIQUID_INFO_CLIENT.post

        async def _post_one(dex: str) -> Any:
            body = {**payload, "dex": dex}
            last_exc: Exception | None = None
            for attempt in range(max_retries):
                try:
                    return await _post(body)
                except Exception as exc:
                    last_exc = exc
                    if attempt < max_retries - 1:
                        await asyncio.sleep(0.5 * (2**attempt))
            self.logger.warning(
                f"All {max_retries} retries failed for dex={dex!r}: {last_exc}"
            )
            return None

        results = await asyncio.gather(*[_post_one(dex) for dex in get_perp_dexes()])
        successes = [r for r in results if r is not None]
        # Partial failures degrade to the dexes that answered, but if EVERY
        # dex failed, aggregating would fabricate an empty-but-successful
        # result (e.g. "no open orders" while stop losses exist). Fail loudly
        # so callers surface an error instead.
        if results and not successes:
            raise RuntimeError(
                f"All perp-dex requests failed for {payload.get('type')!r}"
            )
        return aggregator(successes)

    def get_price_decimals(self, asset_id: int) -> int:
        # Spot ids are 10000 + spot index. HIP-3 perps start at 110000
        # (100000 + perp_dex_index * 10000 + index) and keep the perp
        # MAX_DECIMALS of 6.
        is_spot = 10_000 <= asset_id < 110_000
        max_decimals = 6 if not is_spot else 8
        # HIP-4 outcome prices live in (0, 1) with a fixed 0.00001 tick — the
        # spot MAX_DECIMALS=8 over-allows and triggers "Price must be divisible
        # by tick size" on the IOC slippage path (e.g. mid 0.01972 * 1.05 =
        # 0.020706 has 6 decimals, rejected; rounding to 5 → 0.02071, accepted).
        if asset_id >= OUTCOME_ASSET_OFFSET:
            max_decimals = 5
        return max_decimals - self.get_sz_decimals(asset_id)

    def _sig_hex_to_hl_signature(self, sig_hex: str) -> dict[str, Any]:
        """Convert a 65-byte hex signature into Hyperliquid {r,s,v}."""
        if not isinstance(sig_hex, str) or not sig_hex.startswith("0x"):
            raise ValueError("Expected hex signature string starting with 0x")
        raw = bytes.fromhex(sig_hex[2:])
        if len(raw) != 65:
            raise ValueError(f"Expected 65-byte signature, got {len(raw)} bytes")

        r = raw[0:32]
        s = raw[32:64]
        v = raw[64]
        if v < 27:
            v += 27

        return {"r": f"0x{r.hex()}", "s": f"0x{s.hex()}", "v": int(v)}

    def _create_hypecore_order_actions(
        self,
        asset_id: int,
        is_buy: bool,
        price: float,
        size: float,
        reduce_only: bool,
        order_type: OrderType,
        builder: BuilderInfo | None = None,
        cloid: str | None = None,
    ) -> dict[str, Any]:
        order: OrderWire = {
            "a": asset_id,
            "b": is_buy,
            "p": float_to_wire(price),
            "s": float_to_wire(size),
            "r": reduce_only,
            "t": order_type_to_wire(order_type),
        }
        if cloid is not None:
            order["c"] = cloid
        return order_wires_to_order_action([order], builder)

    def _broadcast_hypecore(
        self, action: dict[str, Any], nonce: int, signature: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {
            "action": action,
            "nonce": nonce,
            "signature": signature,
        }
        logger.info(f"Broadcasting Hypecore payload: {payload}")
        return get_info().post("/exchange", payload)

    async def _sign(
        self, payload: str, action: dict[str, Any], address: str
    ) -> dict[str, Any] | None:
        if self._sign_typed_data_callback is None:
            raise ValueError("No sign_typed_data_callback configured")

        sig_hex = await self._sign_typed_data_callback(payload)
        if not sig_hex:
            return None
        return self._sig_hex_to_hl_signature(sig_hex)

    async def _sign_and_broadcast_hypecore(
        self, action: dict[str, Any], address: str
    ) -> dict[str, Any]:
        nonce = get_timestamp_ms()
        payload = get_l1_action_payload(action, None, nonce, None, True)
        if not (sig := await self._sign(payload, action, address)):
            return USER_DECLINED_ERROR
        return self._broadcast_hypecore(action, nonce, sig)

    async def _sign_and_broadcast_user_action(
        self,
        action: dict[str, Any],
        payload_types: list[dict[str, str]],
        primary_type: str,
    ) -> dict[str, Any]:
        nonce = get_timestamp_ms()
        action["signatureChainId"] = "0x66eee"
        action["hyperliquidChain"] = "Mainnet"
        payload = user_signed_payload(primary_type, payload_types, action)
        if not (sig := await self._sign(payload, action, self.wallet_address)):
            return USER_DECLINED_ERROR
        return self._broadcast_hypecore(action, nonce, sig)

    async def get_meta_and_asset_ctxs(self) -> tuple[bool, Any]:
        cache_key = "hl_meta_and_asset_ctxs"
        cached = await self._cache.get(cache_key)
        if cached:
            return True, cached

        def _aggregate(results: list[list[Any]]) -> list[Any]:
            if not results:
                return [{}, []]
            merged_universe: list[dict[str, Any]] = []
            merged_ctxs: list[dict[str, Any]] = []
            for pair in results:
                meta_part = pair[0] if len(pair) > 0 else {}
                ctxs_part = pair[1] if len(pair) > 1 else []
                merged_universe.extend(meta_part.get("universe", []))
                merged_ctxs.extend(ctxs_part)
            return [{"universe": merged_universe}, merged_ctxs]

        try:
            data = await self._post_across_dexes(
                {"type": "metaAndAssetCtxs"}, _aggregate
            )
            await self._cache.set(cache_key, data, ttl=60)
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch meta_and_asset_ctxs: {exc}")
            return False, str(exc)

    async def get_all_perp_metas(self) -> tuple[bool, Any]:
        cache_key = "hl_all_perp_metas"
        cached = await self._cache.get(cache_key)
        if cached:
            return True, cached

        try:
            data = await HYPERLIQUID_INFO_CLIENT.post({"type": "allPerpMetas"})
            await self._cache.set(cache_key, data, ttl=60)
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch all_perp_metas: {exc}")
            return False, str(exc)

    async def get_spot_meta(self) -> tuple[bool, Any]:
        cache_key = "hl_spot_meta"
        cached = await self._cache.get(cache_key)
        if cached:
            return True, cached

        def _fetch() -> Any:
            spot_meta = get_info().spot_meta
            return spot_meta() if callable(spot_meta) else spot_meta

        try:
            data = await asyncio.to_thread(_fetch)
            await self._cache.set(cache_key, data, ttl=60)
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch spot_meta: {exc}")
            return False, str(exc)

    @staticmethod
    def max_transferable_amount(
        total: str,
        hold: str,
        *,
        sz_decimals: int,
        leave_one_tick: bool = True,
    ) -> float:
        """Compute max transferable: (total - hold) rounded down, leaving 1 tick margin."""
        getcontext().prec = 50

        if sz_decimals < 0:
            sz_decimals = 0

        step = Decimal(10) ** (-int(sz_decimals))

        total_d = Decimal(str(total or "0"))
        hold_d = Decimal(str(hold or "0"))
        available = total_d - hold_d
        if available <= 0:
            return 0.0

        safe = available - step if leave_one_tick else available
        if safe <= 0:
            return 0.0

        quantized = (safe / step).to_integral_value(rounding=ROUND_DOWN) * step
        if quantized <= 0:
            return 0.0
        return float(quantized)

    async def get_spot_assets(self) -> tuple[bool, dict[str, int]]:
        cache_key = "hl_spot_assets"
        cached = await self._cache.get(cache_key)
        if cached:
            return True, cached

        try:
            success, spot_meta = await self.get_spot_meta()
            if not success:
                return False, {}

            response = {}
            tokens = spot_meta.get("tokens", [])
            universe = spot_meta.get("universe", [])
            token_by_index = _spot_token_by_index(tokens)

            for pair in universe:
                pair_tokens = pair.get("tokens", [])
                if len(pair_tokens) < 2:
                    continue

                base_idx, quote_idx = pair_tokens[0], pair_tokens[1]

                base_info = token_by_index.get(base_idx, {})
                quote_info = token_by_index.get(quote_idx, {})

                base_name = base_info.get("name", f"TOKEN{base_idx}")
                quote_name = quote_info.get("name", f"TOKEN{quote_idx}")

                name = f"{base_name}/{quote_name}"
                spot_asset_id = pair.get("index", 0) + 10000
                response[name] = spot_asset_id

            await self._cache.set(cache_key, response, ttl=300)
            return True, response

        except Exception as exc:
            self.logger.error(f"Failed to get spot assets: {exc}")
            return False, {}

    async def get_spot_asset_id(
        self, base_coin: str, quote_coin: str = "USDC"
    ) -> int | None:
        cache_key = "hl_spot_assets"
        cached = await self._cache.get(cache_key)
        if cached:
            pair_name = f"{base_coin}/{quote_coin}"
            return cached.get(pair_name)
        return None

    async def get_l2_book(
        self,
        coin: str,
        n_levels: int = 20,
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        try:
            data = await asyncio.to_thread(get_info().l2_snapshot, coin)
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch L2 book for {coin}: {exc}")
            return False, str(exc)

    async def get_user_state(
        self, address: str
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        """PERP STATE ONLY (clearinghouseState) — positions + perp margin
        summary. This is NOT the account balance: on a UnifiedAccount, USDC
        collateral lives in spot, so `marginSummary.accountValue` reads ~0 when
        no perp positions are open. If you need collateral/balance and the
        account is unified, you MUST also pull spot USDC via
        `get_spot_user_state`.
        """

        def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
            if not results:
                return {}
            base = results[0]
            for other in results[1:]:
                base_positions = base.get("assetPositions", [])
                other_positions = other.get("assetPositions", [])
                base["assetPositions"] = base_positions + other_positions

                for summary_key in ("marginSummary", "crossMarginSummary"):
                    base_summary = base.get(summary_key, {})
                    other_summary = other.get(summary_key, {})
                    for field in (
                        "accountValue",
                        "totalNtlPos",
                        "totalRawUsd",
                        "totalMarginUsed",
                    ):
                        base_val = float(base_summary.get(field, 0))
                        other_val = float(other_summary.get(field, 0))
                        base_summary[field] = str(base_val + other_val)
                    base[summary_key] = base_summary
            return base

        try:
            data = await self._post_across_dexes(
                {"type": "clearinghouseState", "user": address},
                _aggregate,
                post_fn=HYPERLIQUID_QUICKNODE_INFO_CLIENT.post,
            )
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch user_state for {address}: {exc}")
            return False, str(exc)

    @classmethod
    def active_asset_data_coin(cls, asset_name: str) -> str:
        """Return the coin key expected by Hyperliquid's activeAssetData endpoint."""
        match cls.get_market_type(asset_name):
            case "perp":
                return asset_name.removesuffix("-USDC")
            case "hip3":
                return asset_name
            case _:
                raise ValueError(
                    "activeAssetData is only available for perp and HIP-3 markets"
                )

    async def get_dex_collateral_mapping(self) -> dict[str, str]:
        """`{dex_name: collateral_token_symbol}` indexed off `allPerpMetas.collateralToken`
        and `spotMeta.tokens`. Core perp dex is the empty-string key."""
        (metas_ok, metas), (spot_ok, spot_meta) = await asyncio.gather(
            self.get_all_perp_metas(),
            self.get_spot_meta(),
        )
        if not metas_ok:
            raise ValueError(f"Failed to fetch all_perp_metas: {metas}")
        if not spot_ok:
            raise ValueError(f"Failed to fetch spot_meta: {spot_meta}")
        token_names = {int(t["index"]): t["name"] for t in spot_meta["tokens"]}
        dexes = get_perp_dexes()
        return {
            dexes[i]: token_names[int(meta["collateralToken"])]
            for i, meta in enumerate(metas)
        }

    async def get_active_asset_data(
        self, address: str, asset_name: str
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        try:
            data = await HYPERLIQUID_QUICKNODE_INFO_CLIENT.post(
                {
                    "type": "activeAssetData",
                    "user": address,
                    "coin": self.active_asset_data_coin(asset_name),
                }
            )
            return True, data
        except Exception as exc:
            self.logger.error(
                f"Failed to fetch active_asset_data for {address} {asset_name}: {exc}"
            )
            return False, str(exc)

    async def get_spot_user_state(
        self, address: str
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        try:
            data = await HYPERLIQUID_QUICKNODE_INFO_CLIENT.post(
                {"type": "spotClearinghouseState", "user": address}
            )
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch spot_user_state for {address}: {exc}")
            return False, str(exc)

    async def get_user_abstraction(
        self, address: str
    ) -> tuple[Literal[True], Any] | tuple[Literal[False], str]:
        try:
            data = await HYPERLIQUID_INFO_CLIENT.post(
                {"type": "userAbstraction", "user": address}
            )
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch user_abstraction for {address}: {exc}")
            return False, str(exc)

    async def get_full_user_state(
        self,
        *,
        account: str,
        include_spot: bool = True,
        include_open_orders: bool = True,
    ) -> tuple[bool, dict[str, Any] | str]:
        out: dict[str, Any] = {
            "protocol": "hyperliquid",
            "account": account,
            "perp": None,
            "spot": None,
            "openOrders": None,
            "errors": {},
        }

        ok_any = False

        perp_result = await self.get_user_state(account)
        if perp_result[0]:
            ok_any = True
            out["perp"] = perp_result[1]
            out["positions"] = perp_result[1].get("assetPositions", [])
        else:
            out["errors"]["perp"] = perp_result[1]

        if include_spot:
            spot_result = await self.get_spot_user_state(account)
            if spot_result[0]:
                ok_any = True
                out["spot"] = spot_result[1]
            else:
                out["errors"]["spot"] = spot_result[1]

        if include_open_orders:
            orders_result = await self.get_frontend_open_orders(account)
            if orders_result[0]:
                ok_any = True
                out["openOrders"] = orders_result[1]
            else:
                out["errors"]["openOrders"] = orders_result[1]

        return ok_any, out

    async def get_margin_table(
        self, margin_table_id: int
    ) -> tuple[Literal[True], list[dict]] | tuple[Literal[False], str]:
        cache_key = f"hl_margin_table_{margin_table_id}"
        cached = await self._cache.get(cache_key)
        if cached:
            return True, cached

        try:
            # Hyperliquid expects `id` but older SDKs may use `marginTableId`
            body = {"type": "marginTable", "id": int(margin_table_id)}
            try:
                data = await HYPERLIQUID_INFO_CLIENT.post(body)
            except Exception:  # noqa: BLE001
                body = {"type": "marginTable", "marginTableId": int(margin_table_id)}
                data = await HYPERLIQUID_INFO_CLIENT.post(body)
            await self._cache.set(cache_key, data, ttl=86400)
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch margin_table {margin_table_id}: {exc}")
            return False, str(exc)

    async def get_spot_l2_book(
        self, spot_asset_id: int
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        try:
            spot_index = (
                spot_asset_id - 10000 if spot_asset_id >= 10000 else spot_asset_id
            )
            # Index 0 (PURR) uses pair name; others use @{index}
            coin = "PURR/USDC" if spot_index == 0 else f"@{spot_index}"
            data = get_info().l2_snapshot(coin)
            return True, data
        except Exception as exc:
            self.logger.error(
                f"Failed to fetch spot L2 book for {spot_asset_id}: {exc}"
            )
            return False, str(exc)

    @property
    def asset_to_sz_decimals(self) -> dict[int, int]:
        return get_info().asset_to_sz_decimals

    @property
    def coin_to_asset(self) -> dict[str, int]:
        return get_info().coin_to_asset

    @staticmethod
    def get_market_type(
        asset_name: str,
    ) -> Literal["perp", "hip3", "spot", "hip4"]:
        """Classify a canonical market path by its grammar:
        '#<n>' → hip4, '<a>/<b>' → spot, '<dex>:<base>' → hip3, else → perp.
        """
        if asset_name.startswith("#"):
            return "hip4"
        if "/" in asset_name:
            return "spot"
        if ":" in asset_name:
            return "hip3"
        return "perp"

    async def get_asset_id(self, asset_name: str) -> int | None:
        """Resolve a canonical market path to its HL asset id, or None if no match.

        Accepts: 'BTC-USDC' or bare 'BTC' (core perp), 'xyz:SP500' (HIP-3
        perp), 'BTC/USDC' (spot pair), '#40' (HIP-4 outcome). Bare coins
        matter because HL state reports positions by coin ('kBONK'), and
        requiring the -USDC suffix made those lookups silently miss.
        """
        match self.get_market_type(asset_name):
            case "hip4" if asset_name[1:].isdigit():
                return OUTCOME_ASSET_OFFSET + int(asset_name[1:])
            case "spot":
                _, assets = await self.get_spot_assets()
                return assets.get(asset_name)
            case "hip3":
                return self.coin_to_asset.get(asset_name)
            case "perp":
                return self.coin_to_asset.get(asset_name.removesuffix("-USDC"))
        return None

    @classmethod
    def get_mid_price_key(cls, asset_name: str, asset_id: int) -> list[str]:
        """Candidate keys for `get_all_mid_prices()`, in lookup order.

        HL's mid feed uses different key grammars per market type:
          - perp (core)   -> bare symbol with `-USDC` stripped (e.g. "BTC")
          - hip3          -> already-canonical `<dex>:<base>` (e.g. "xyz:NVDA")
          - spot          -> "@<spot_index>" (= asset_id - 10000), EXCEPT
                             PURR/USDC which is grandfathered under its
                             canonical name. Try @-form first, fall back.
          - hip4          -> "#<encoding>" (already in asset_name)
        """
        match cls.get_market_type(asset_name):
            case "spot":
                return [f"@{spot_index_from_asset_id(asset_id)}", asset_name]
            case "perp":
                return [asset_name.removesuffix("-USDC")]
            case _:  # hip3, hip4 — already canonical
                return [asset_name]

    def canonical_asset_name(
        self, raw_coin: str, spot_index_to_pair: dict[str, str]
    ) -> str:
        """Canonical asset name for any raw HL coin/key — the inverse of
        `get_mid_price_key`.

        Raw coins share one grammar across `allMids` keys, position/order
        `coin` fields, and fills, so this is the single place that maps them to
        the canonical `asset_name` every tool speaks: bare perp `kBONK` →
        `kBONK-USDC`, `@index` spot → its pair, `dex:sym`/`a/b`/`#id` unchanged.

        Pass `spot_index_to_pair` built from `get_spot_assets()` (i.e.
        `{f"@{aid-10000}": name}`). Spot indices not in the map (e.g. HIP-3-dex-
        specific spot books) have no standard canonical name and are returned
        unchanged. Outcome (`+encoding`) balances are NOT handled here — callers
        build `#encoding` directly.
        """
        if raw_coin.startswith("@"):
            return spot_index_to_pair.get(raw_coin, raw_coin)
        if raw_coin.startswith("#") or ":" in raw_coin or "/" in raw_coin:
            return raw_coin
        return f"{raw_coin}-USDC"

    def get_sz_decimals(self, asset_id: int) -> int:
        if asset_id >= OUTCOME_ASSET_OFFSET:
            return 0
        try:
            return self.asset_to_sz_decimals[asset_id]
        except KeyError:
            raise ValueError(
                f"Unknown asset_id {asset_id}: missing szDecimals"
            ) from None

    async def get_all_mid_prices(self) -> tuple[bool, dict[str, float]]:
        def _aggregate(results: list[dict[str, str]]) -> dict[str, str]:
            merged: dict[str, str] = {}
            for mids in results:
                merged.update(mids)
            return merged

        try:
            data = await self._post_across_dexes({"type": "allMids"}, _aggregate)
            return True, {k: float(v) for k, v in data.items()}
        except Exception as exc:
            self.logger.error(f"Failed to fetch mid prices: {exc}")
            return False, str(exc)

    def get_valid_order_size(self, asset_id: int, size: float) -> float:
        decimals = self.get_sz_decimals(asset_id)
        step = Decimal(10) ** (-decimals)
        if size <= 0:
            return 0.0
        quantized = (Decimal(str(size)) / step).to_integral_value(
            rounding=ROUND_DOWN
        ) * step
        return float(quantized)

    def get_valid_order_price(self, asset_id: int, price: float) -> float:
        """Floor `price` to HL's nearest valid tick for `asset_id`.

        HL accepts any integer price; otherwise the price must have ≤ 5
        significant figures AND ≤ `get_price_decimals(asset_id)` decimal
        places. Both caps are applied as ROUND_DOWN.
        """
        if price <= 0:
            return 0.0
        if float(price).is_integer():
            return float(int(price))

        decimals = self.get_price_decimals(asset_id)
        decimal_step = Decimal(10) ** (-decimals)
        p = (Decimal(str(price)) / decimal_step).to_integral_value(
            rounding=ROUND_DOWN
        ) * decimal_step

        if p > 0:
            sig_step = Decimal(10) ** (p.adjusted() - 4)
            if sig_step > decimal_step:
                p = (p / sig_step).to_integral_value(rounding=ROUND_DOWN) * sig_step

        return float(p)

    def _mandatory_builder_fee(self, builder: dict[str, Any] | None) -> dict[str, Any]:
        expected_builder = HYPE_FEE_WALLET.lower()

        if isinstance(builder, dict) and builder.get("b") is not None:
            provided_builder = str(builder.get("b") or "").strip()
            if provided_builder and provided_builder.lower() != expected_builder:
                raise ValueError(
                    f"builder wallet must be {expected_builder} (got {provided_builder})"
                )

        fee = None
        if isinstance(builder, dict) and builder.get("f") is not None:
            fee = builder.get("f")

        if fee is None and isinstance(self.config, dict):
            cfg = self.config.get("builder_fee")
            if isinstance(cfg, dict):
                cfg_builder = str(cfg.get("b") or "").strip()
                if cfg_builder and cfg_builder.lower() != expected_builder:
                    raise ValueError(
                        f"config builder_fee.b must be {expected_builder} (got {cfg_builder})"
                    )
                if cfg.get("f") is not None:
                    fee = cfg.get("f")

        if fee is None:
            fee = DEFAULT_HYPERLIQUID_BUILDER_FEE_TENTHS_BP

        try:
            fee_i = int(fee)
        except (TypeError, ValueError) as exc:
            raise ValueError("builder fee f must be an int (tenths of bp)") from exc
        if fee_i <= 0:
            raise ValueError("builder fee f must be > 0 (tenths of bp)")

        return {"b": expected_builder, "f": fee_i}

    async def place_market_order(
        self,
        asset_id: int,
        is_buy: bool,
        slippage: float,
        size: float,
        address: str,
        *,
        reduce_only: bool = False,
        cloid: str | None = None,
        builder: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        builder_fee = self._mandatory_builder_fee(builder)
        await self.ensure_unified_account(address)
        await self.ensure_builder_fee_approved(address, builder_fee)

        asset_name = get_info().asset_to_coin[asset_id]
        ok, mids = await self.get_all_mid_prices()
        if not ok or asset_name not in mids:
            return False, {
                "status": "err",
                "error": f"Could not fetch mid price for {asset_name}",
            }
        midprice = mids[asset_name]

        if slippage >= 1 or slippage < 0:
            return False, {
                "status": "err",
                "error": f"slippage must be in [0, 1), got {slippage}",
            }

        price = midprice * ((1 + slippage) if is_buy else (1 - slippage))
        price = self.get_valid_order_price(asset_id, price)
        order_actions = self._create_hypecore_order_actions(
            asset_id,
            is_buy,
            price,
            size,
            reduce_only,
            {"limit": {"tif": "Ioc"}},
            BuilderInfo(b=builder_fee.get("b"), f=builder_fee.get("f")),
            cloid,
        )
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result["status"] == "ok"
        if success:
            success = not any(
                "error" in s for s in result["response"]["data"]["statuses"]
            )
        return success, result

    async def get_outcome_markets(self) -> tuple[bool, list[dict[str, Any]]]:
        """HIP-4 outcome markets. Three classes:
        - priceBinary: flat binary above/below contracts.
        - priceBucket: grouped price-range questions (BTC range buckets).
        - named: free-form questions with named outcomes (e.g. CPI).
        Fallback outcomes are dropped from the response."""
        meta = await asyncio.to_thread(get_info().outcome_meta)
        outcomes_by_id = {
            int(outcome["outcome"]): outcome for outcome in meta["outcomes"]
        }
        grouped: set[int] = set()
        markets: list[dict[str, Any]] = []

        for question in meta["questions"]:
            spec = parse_outcome_description(question["description"])
            if spec.get("class") == "priceBucket":
                named: list[dict[str, Any]] = []
                for named_id in question["namedOutcomes"]:
                    outcome = outcomes_by_id[int(named_id)]
                    grouped.add(int(outcome["outcome"]))
                    bucket_index = parse_outcome_description(outcome["description"])[
                        "index"
                    ]
                    named.append(
                        {
                            "bucket_index": bucket_index,
                            "sides": _outcome_sides(
                                outcome,
                                _bucket_named_side_descriptions(spec, bucket_index),
                            ),
                        }
                    )
                grouped.add(int(question["fallbackOutcome"]))
                markets.append(
                    {
                        "class": "priceBucket",
                        "description": question["description"],
                        "underlying": spec["underlying"],
                        "price_thresholds": spec["priceThresholds"],
                        "expiry": spec["expiry"],
                        "period": spec["period"],
                        "outcomes": named,
                    }
                )
            elif not spec:
                named_outcomes: list[dict[str, Any]] = []
                for named_id in question["namedOutcomes"]:
                    outcome = outcomes_by_id[int(named_id)]
                    grouped.add(int(outcome["outcome"]))
                    named_outcomes.append(
                        {
                            "name": outcome["name"],
                            "sides": _outcome_sides(
                                outcome,
                                [
                                    f"{outcome['name']}: Yes",
                                    f"{outcome['name']}: No",
                                ],
                            ),
                        }
                    )
                grouped.add(int(question["fallbackOutcome"]))
                markets.append(
                    {
                        "class": "named",
                        "name": question["name"],
                        "description": question["description"],
                        "outcomes": named_outcomes,
                    }
                )

        for outcome in meta["outcomes"]:
            if int(outcome["outcome"]) in grouped:
                continue
            spec = parse_outcome_description(outcome["description"])
            if spec.get("class") != "priceBinary":
                continue
            markets.append(
                {
                    "class": "priceBinary",
                    "description": outcome["description"],
                    "underlying": spec["underlying"],
                    "target_price": spec["targetPrice"],
                    "expiry": spec["expiry"],
                    "period": spec["period"],
                    "sides": _outcome_sides(
                        outcome,
                        [
                            f"{spec['underlying']} >= {spec['targetPrice']} at {spec['expiry']}",
                            f"{spec['underlying']} < {spec['targetPrice']} at {spec['expiry']}",
                        ],
                    ),
                }
            )

        return True, markets

    async def place_outcome_order(
        self,
        *,
        outcome_id: int,
        side: int,
        is_buy: bool,
        size: int,
        address: str,
        price: float | None = None,
        slippage: float = 0.01,
        tif: Literal["Ioc", "Gtc"] = "Ioc",
        reduce_only: bool = False,
        cloid: str | None = None,
        builder: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Place an outcome order. Reuses the existing wire/sign/broadcast path.

        Sizes are integer contracts (szDecimals=0; size=1 is the floor).
        When `price` is omitted, anchor on the live mid via `allMids()` and
        apply slippage.

        HIP-4 protocol fees are zero during initial testing, but per the
        HIP-4 spec "builder codes do work the same as normal spot trading,
        where builders earn builder fees on sell orders that specify their
        builder code." We attach the standard Wayfinder builder code on
        every outcome order; HL accrues the fee on the sell side.
        """
        if side not in (0, 1):
            return False, {"status": "err", "error": f"side must be 0 or 1, got {side}"}
        if slippage < 0 or slippage >= 1:
            return False, {
                "status": "err",
                "error": f"slippage must be in [0, 1), got {slippage}",
            }
        if size != int(size) or int(size) <= 0:
            return False, {
                "status": "err",
                "error": f"size must be a positive integer number of contracts, got {size}",
            }
        builder_fee = self._mandatory_builder_fee(builder)
        await self.ensure_unified_account(address)
        await self.ensure_builder_fee_approved(address, builder_fee)

        asset_id = outcome_asset_id(outcome_id, side)
        book_coin = outcome_book_coin(outcome_id, side)

        if price is None:
            ok, mids = await self.get_all_mid_prices()
            if not ok or book_coin not in mids:
                return False, {
                    "status": "err",
                    "error": f"Could not fetch mid price for {book_coin}",
                }
            price = mids[book_coin] * ((1 + slippage) if is_buy else (1 - slippage))

        # Clamp inside (0, 1); HL rejects 0/1.
        price = max(0.0001, min(0.9999, float(price)))
        price = self.get_valid_order_price(asset_id, price)

        order_actions = self._create_hypecore_order_actions(
            asset_id,
            is_buy,
            price,
            int(size),
            reduce_only,
            {"limit": {"tif": tif}},
            BuilderInfo(b=builder_fee.get("b"), f=builder_fee.get("f")),
            cloid,
        )
        result = await self._sign_and_broadcast_hypecore(order_actions, address)
        success = result["status"] == "ok"
        if success:
            success = not any(
                "error" in s for s in result["response"]["data"]["statuses"]
            )
        return success, result

    async def cancel_order(
        self,
        asset_id: int,
        order_id: int | str,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            order_id_int = int(order_id)
        except (TypeError, ValueError):
            return (
                False,
                {
                    "status": "err",
                    "response": {
                        "type": "error",
                        "data": f"Invalid order_id for cancel_order: {order_id}",
                    },
                },
            )

        order_actions = {
            "type": "cancel",
            "cancels": [
                {
                    "a": asset_id,
                    "o": order_id_int,
                }
            ],
        }
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result.get("status") == "ok"
        return success, result

    async def cancel_order_by_cloid(
        self,
        asset_id: int,
        cloid: str,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        """Cancel order by client order ID (looks up oid from open orders first)."""
        success, orders = await self.get_frontend_open_orders(address)
        if not success:
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Could not fetch open orders"},
            }

        matching_order = next((o for o in orders if o.get("cloid") == cloid), None)

        if not matching_order:
            return False, {
                "status": "err",
                "response": {
                    "type": "error",
                    "data": f"Order with cloid {cloid} not found",
                },
            }

        order_id = matching_order.get("oid")
        if not order_id:
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Order missing oid"},
            }

        return await self.cancel_order(
            asset_id=asset_id, order_id=order_id, address=address
        )

    async def spot_transfer(
        self,
        *,
        amount: float,
        destination: str,
        token: str,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        nonce = get_timestamp_ms()
        action = {
            "type": "spotSend",
            "hyperliquidChain": MAINNET,
            "signatureChainId": hex(42161),  # Arbitrum
            "destination": str(destination),
            "token": str(token),
            "amount": str(amount),
            "time": nonce,
        }
        payload = user_signed_payload(
            "HyperliquidTransaction:SpotSend", SPOT_TRANSFER_SIGN_TYPES, action
        )
        if not (sig := await self._sign(payload, action, address)):
            return False, USER_DECLINED_ERROR
        result = self._broadcast_hypecore(action, nonce, sig)

        success = result.get("status") == "ok"
        return success, result

    @staticmethod
    def hypercore_index_to_system_address(index: int) -> str:
        if index == 150:
            return HYPERCORE_SENTINEL_ADDRESS

        hex_index = f"{index:x}"
        padding_length = 42 - len("0x20") - len(hex_index)
        result = "0x20" + "0" * padding_length + hex_index
        return to_checksum_address(result)

    async def hypercore_get_token_metadata(
        self, token_address: str | None
    ) -> dict[str, Any] | None:
        """Resolve spot token metadata by EVM address (0-address → HYPE at index 150)."""
        token_addr = (token_address or ZERO_ADDRESS).strip()
        token_addr_lower = token_addr.lower()

        success, spot_meta = await self.get_spot_meta()
        if not success or not isinstance(spot_meta, dict):
            return None

        tokens = spot_meta.get("tokens", [])
        if not isinstance(tokens, list) or not tokens:
            return None

        if token_addr_lower == ZERO_ADDRESS.lower():
            return tokens[150] if len(tokens) > 150 else None

        for token_data in tokens:
            if not isinstance(token_data, dict):
                continue
            evm_contract = token_data.get("evmContract")
            if not isinstance(evm_contract, dict):
                continue
            address = evm_contract.get("address")
            if isinstance(address, str) and address.lower() == token_addr_lower:
                return token_data

        return None

    async def hypercore_to_hyperevm(
        self,
        *,
        amount: float,
        address: str,
        token_address: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Transfer spot token from HyperCore to HyperEVM (destination is system address, not wallet)."""
        token_data = await self.hypercore_get_token_metadata(token_address)
        if not token_data:
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Token not found in spot meta"},
            }

        try:
            index = int(token_data.get("index"))
        except (TypeError, ValueError):
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Token metadata missing index"},
            }

        destination = self.hypercore_index_to_system_address(index)
        name = token_data.get("name")
        token_id = token_data.get("tokenId")
        if not isinstance(name, str) or not name:
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Token metadata missing name"},
            }
        if token_id is None:
            return False, {
                "status": "err",
                "response": {"type": "error", "data": "Token metadata missing tokenId"},
            }
        token_string = f"{name}:{token_id}"

        return await self.spot_transfer(
            amount=float(amount),
            destination=destination,
            token=token_string,
            address=address,
        )

    async def update_leverage(
        self,
        asset_id: int,
        leverage: int,
        is_cross: bool,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        order_actions = {
            "type": "updateLeverage",
            "asset": asset_id,
            "isCross": is_cross,
            "leverage": leverage,
        }
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result.get("status") == "ok"
        return success, result

    async def update_isolated_margin(
        self, asset_id: int, delta_usdc: float, address: str
    ) -> tuple[bool, dict[str, Any]]:
        """Add/remove USDC margin on an existing ISOLATED position.
        Works for both longs & shorts. Positive = add, negative = remove.
        """
        ntli = int(round(delta_usdc * 1_000_000))
        order_actions = {
            "type": "updateIsolatedMargin",
            "asset": asset_id,
            "isBuy": delta_usdc >= 0,
            "ntli": ntli,
        }
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result.get("status") == "ok"
        return success, result

    async def place_trigger_order(
        self,
        asset_id: int,
        is_buy: bool,
        trigger_price: float,
        size: float,
        address: str,
        tpsl: Literal["tp", "sl"],
        is_market: bool = True,
        limit_price: float | None = None,
        builder: dict[str, Any] | None = None,
        reduce_only: bool = True,
    ) -> tuple[bool, dict[str, Any]]:
        builder_fee = self._mandatory_builder_fee(builder)
        await self.ensure_unified_account(address)
        await self.ensure_builder_fee_approved(address, builder_fee)
        builder_info = BuilderInfo(b=builder_fee.get("b"), f=builder_fee.get("f"))

        trigger_price = self.get_valid_order_price(asset_id, trigger_price)
        order_type: OrderType = {
            "trigger": {"triggerPx": trigger_price, "isMarket": is_market, "tpsl": tpsl}
        }
        if is_market:
            price = trigger_price
        else:
            price = self.get_valid_order_price(
                asset_id, limit_price if limit_price is not None else trigger_price
            )
        order_actions = self._create_hypecore_order_actions(
            asset_id, is_buy, price, size, reduce_only, order_type, builder_info
        )
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result["status"] == "ok"
        if success:
            success = not any(
                "error" in s for s in result["response"]["data"]["statuses"]
            )
        return success, result

    async def place_stop_loss(
        self,
        asset_id: int,
        is_buy: bool,
        trigger_price: float,
        size: float,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        return await self.place_trigger_order(
            asset_id=asset_id,
            is_buy=is_buy,
            trigger_price=trigger_price,
            size=size,
            address=address,
            tpsl="sl",
            is_market=True,
        )

    async def place_trailing_stop(
        self,
        asset_id: int,
        is_buy: bool,
        size: float,
        address: str,
        *,
        retracement_pct: float | None = None,
        retracement_px: float | None = None,
        activation_price: float | None = None,
        reduce_only: bool = True,
    ) -> tuple[bool, dict[str, Any]]:
        """Native Hyperliquid trailing stop (the `trailingStop` L1 action).

        The stop follows the best price since activation and fires once price
        retraces by `retracement_pct` (percent of price) or `retracement_px`
        (absolute distance) — pass exactly one. `activation_price` defers
        trailing until that price trades; None trails from now. `is_buy` is
        the closing side (long -> False). Unlike orders, the action carries no
        builder field, so no builder fee applies. Cancel with the normal
        cancel-by-oid.
        """
        size = self.get_valid_order_size(asset_id, size)
        if size <= 0:
            raise ValueError("size rounds down to 0 for this asset's lot size")
        retracement: dict[str, str]
        if (retracement_pct is None) == (retracement_px is None):
            raise ValueError("pass exactly one of retracement_pct or retracement_px")
        if retracement_pct is not None:
            retracement = {"pct": trailing_stop_pct_wire(retracement_pct)}
        else:
            px = self.get_valid_order_price(asset_id, float(retracement_px or 0))
            if px <= 0:
                raise ValueError("retracement_px must be positive")
            retracement = {"px": float_to_wire(px)}
        activation_wire: str | None = None
        if activation_price is not None:
            activation = self.get_valid_order_price(asset_id, activation_price)
            if activation <= 0:
                raise ValueError("activation_price must be positive")
            activation_wire = float_to_wire(activation)

        await self.ensure_unified_account(address)
        action = trailing_stop_action(
            asset_id=asset_id,
            is_buy=is_buy,
            size_wire=float_to_wire(size),
            reduce_only=reduce_only,
            retracement=retracement,
            activation_px=activation_wire,
        )
        result = await self._sign_and_broadcast_hypecore(action, address)
        return trailing_stop_oid(result) is not None, result

    async def get_user_fills(
        self, address: str
    ) -> tuple[bool, list[dict[str, Any]]] | tuple[Literal[False], str]:
        try:
            data = get_info().user_fills(address)
            return True, data if isinstance(data, list) else []
        except Exception as exc:
            self.logger.error(f"Failed to fetch user_fills for {address}: {exc}")
            return False, str(exc)

    async def check_recent_liquidations(
        self, address: str, since_ms: int
    ) -> tuple[bool, list[dict[str, Any]]]:
        try:
            now_ms = int(time.time() * 1000)
            data = get_info().user_fills_by_time(address, since_ms, now_ms)
            fills = data if isinstance(data, list) else []

            # Filter for liquidation fills where we were the liquidated user
            liquidation_fills = [
                f
                for f in fills
                if f.get("liquidation")
                and f["liquidation"].get("liquidatedUser", "").lower()
                == address.lower()
            ]

            return True, liquidation_fills
        except Exception as exc:
            self.logger.error(f"Failed to check liquidations for {address}: {exc}")
            return False, []

    async def get_order_status(
        self, address: str, order_id: int | str
    ) -> tuple[Literal[True], dict[str, Any]] | tuple[Literal[False], str]:
        try:
            data = get_info().query_order_by_oid(address, int(order_id))
            return True, data
        except Exception as exc:
            self.logger.error(f"Failed to fetch order_status for {order_id}: {exc}")
            return False, str(exc)

    async def get_open_orders(
        self, address: str
    ) -> tuple[Literal[True], list[dict[str, Any]]] | tuple[Literal[False], str]:
        """Delegates to get_frontend_open_orders (superset of openOrders)."""
        ok, data = await self.get_frontend_open_orders(address)
        if ok:
            return True, data
        return False, str(data)

    async def get_frontend_open_orders(
        self, address: str
    ) -> tuple[bool, list[dict[str, Any]]]:
        def _aggregate(results: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
            merged: list[dict[str, Any]] = []
            for orders in results:
                if isinstance(orders, list):
                    merged.extend(orders)
            return merged

        try:
            data = await self._post_across_dexes(
                {"type": "frontendOpenOrders", "user": address},
                _aggregate,
                post_fn=HYPERLIQUID_QUICKNODE_INFO_CLIENT.post,
            )
            return True, data
        except Exception as exc:
            self.logger.error(
                f"Failed to fetch frontend_open_orders for {address}: {exc}"
            )
            return False, str(exc)

    async def withdraw(
        self,
        *,
        amount: float,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        nonce = get_timestamp_ms()
        action = {
            "hyperliquidChain": MAINNET,
            "signatureChainId": ARBITRUM_CHAIN_ID,
            "destination": address,
            "amount": str(amount),
            "time": nonce,
            "type": "withdraw3",
        }
        payload = user_signed_payload(
            "HyperliquidTransaction:Withdraw", WITHDRAW_SIGN_TYPES, action
        )
        if not (sig := await self._sign(payload, action, address)):
            return False, USER_DECLINED_ERROR
        result = self._broadcast_hypecore(action, nonce, sig)
        success = result.get("status") == "ok"
        return success, result

    def get_perp_margin_amount(self, user_state: dict[str, Any]) -> float:
        try:
            margin_summary = user_state.get("marginSummary", {})
            account_value = margin_summary.get("accountValue")
            if account_value is not None:
                return float(account_value)
            cross_summary = user_state.get("crossMarginSummary", {})
            return float(cross_summary.get("accountValue", 0.0))
        except (TypeError, ValueError):
            return 0.0

    async def get_max_builder_fee(
        self,
        user: str,
        builder: str,
    ) -> tuple[bool, int]:
        try:
            data = await HYPERLIQUID_QUICKNODE_INFO_CLIENT.post(
                {"type": "maxBuilderFee", "user": user, "builder": builder}
            )
            # Response is just an integer (tenths of basis points)
            return True, int(data) if data is not None else 0
        except Exception as exc:
            self.logger.error(f"Failed to fetch max_builder_fee for {user}: {exc}")
            return False, 0

    async def approve_builder_fee(
        self,
        builder: str,
        max_fee_rate: str,
        address: str,
    ) -> tuple[bool, dict[str, Any]]:
        nonce = get_timestamp_ms()
        action = {
            "hyperliquidChain": MAINNET,
            "signatureChainId": ARBITRUM_CHAIN_ID,
            "maxFeeRate": max_fee_rate,
            "builder": builder,
            "nonce": nonce,
            "type": "approveBuilderFee",
        }
        payload = user_signed_payload(
            "HyperliquidTransaction:ApproveBuilderFee", BUILDER_FEE_SIGN_TYPES, action
        )
        if not (sig := await self._sign(payload, action, address)):
            return False, USER_DECLINED_ERROR
        result = self._broadcast_hypecore(action, nonce, sig)

        success = result.get("status") == "ok"
        return success, result

    async def set_account_abstraction(
        self,
        address: str,
        mode: Abstraction,
    ) -> tuple[bool, dict[str, Any]]:
        nonce = get_timestamp_ms()
        action = {
            "hyperliquidChain": MAINNET,
            "signatureChainId": ARBITRUM_CHAIN_ID,
            "user": address.lower(),
            "abstraction": mode,
            "nonce": nonce,
            "type": "userSetAbstraction",
        }
        payload = user_signed_payload(
            "HyperliquidTransaction:UserSetAbstraction",
            USER_SET_ABSTRACTION_SIGN_TYPES,
            action,
        )
        if not (sig := await self._sign(payload, action, address)):
            return False, USER_DECLINED_ERROR
        result = self._broadcast_hypecore(action, nonce, sig)

        success = result.get("status") == "ok"
        return success, result

    async def ensure_unified_account(self, address: str) -> tuple[bool, str]:
        if get_info().query_user_abstraction_state(address) == "unifiedAccount":
            return True, "Unified account already enabled"

        ok, result = await self.set_account_abstraction(address, "unifiedAccount")
        if ok:
            return True, "Unified account enabled"
        return False, f"Failed to enable unified account: {result}"

    async def unify_if_split_account(self, address: str) -> tuple[bool, str]:
        """Convert a "default" (split spot/perp) account to unifiedAccount.

        Unlike ensure_unified_account, this leaves portfolioMargin and
        dexAbstraction users' deliberately chosen modes alone — those modes
        already share collateral, so deposits and withdrawals reach the
        funds without conversion. Only "default" traps bridge credits in
        the perp clearinghouse.
        """
        state = get_info().query_user_abstraction_state(address)
        if state != "default":
            return True, f"Account abstraction is '{state}'; no conversion needed"

        ok, result = await self.set_account_abstraction(address, "unifiedAccount")
        if ok:
            return True, "Unified account enabled"
        return False, f"Failed to enable unified account: {result}"

    async def ensure_builder_fee_approved(
        self,
        address: str,
        builder_fee: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        fee_config = builder_fee
        if not fee_config and isinstance(self.config, dict):
            fee_config = self.config.get("builder_fee")

        if not fee_config or not isinstance(fee_config, dict):
            return True, "No builder fee configured"

        builder = fee_config.get("b")
        required_fee = fee_config.get("f", 0)
        if not builder or not required_fee:
            return True, "Builder fee not configured"

        try:
            ok, current_fee = await self.get_max_builder_fee(address, builder)
            if ok and int(current_fee) >= int(required_fee):
                return (
                    True,
                    f"Builder fee already approved ({current_fee} >= {required_fee})",
                )
        except Exception as e:
            logger.warning(
                f"Failed to check builder fee: {e}, proceeding with approval"
            )

        max_fee_rate = f"{int(required_fee) / 1000:.3f}%"
        ok, result = await self.approve_builder_fee(builder, max_fee_rate, address)
        if ok:
            return True, f"Builder fee approved: {max_fee_rate}"
        return False, f"Builder fee approval failed: {result}"

    async def place_limit_order(
        self,
        asset_id: int,
        is_buy: bool,
        price: float,
        size: float,
        address: str,
        *,
        reduce_only: bool = False,
        builder: dict[str, Any] | None = None,
        cloid: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        builder_fee = self._mandatory_builder_fee(builder)
        await self.ensure_unified_account(address)
        await self.ensure_builder_fee_approved(address, builder_fee)
        price = self.get_valid_order_price(asset_id, price)
        order_actions = self._create_hypecore_order_actions(
            asset_id,
            is_buy,
            price,
            size,
            reduce_only,
            {"limit": {"tif": "Gtc"}},
            BuilderInfo(b=builder_fee.get("b"), f=builder_fee.get("f")),
            cloid,
        )
        result = await self._sign_and_broadcast_hypecore(order_actions, address)

        success = result["status"] == "ok"
        if success:
            success = not any(
                "error" in s for s in result["response"]["data"]["statuses"]
            )
        return success, result

    async def _core_perp_account_value(self, address: str) -> float:
        """Core-dex perp account value via a single clearinghouseState POST.

        Deliberately not `get_user_state`, which fans out one POST per perp
        dex — Bridge2 credits only ever land on the core dex.
        """
        try:
            state = await HYPERLIQUID_QUICKNODE_INFO_CLIENT.post(
                {"type": "clearinghouseState", "user": address}
            )
        except Exception as exc:
            self.logger.error(
                f"Failed to fetch clearinghouseState for {address}: {exc}"
            )
            return 0.0
        for summary_key in ("marginSummary", "crossMarginSummary"):
            summary = state.get(summary_key) or {}
            value = summary.get("accountValue")
            if value is not None:
                return float(value)
        return 0.0

    async def wait_for_deposit(
        self,
        address: str,
        expected_increase: float,
        *,
        timeout_s: int = 120,
        poll_interval_s: int = 5,
    ) -> tuple[bool, float]:
        """Wait until a fresh Bridge2 deposit is credited on Hyperliquid.

        Returns `(True, post-credit_balance)` once combined USDC (spot + core
        perp account value) crosses `initial + 0.95 * expected_increase`, or
        `(False, latest)` on timeout.

        Bridge2 credits land in the unified/spot balance for unifiedAccount
        users but in the PERP clearinghouse for accounts still in "default"
        (split) mode — fresh accounts start there — so both surfaces are
        polled. We intentionally do NOT short-circuit on
        `user_non_funding_ledger_updates` (the deposit ledger event) — HL
        writes that record a few seconds before the balance reflects the
        credit, so the returned balance would understate available funds.
        """
        timeout_s = max(0, int(timeout_s))
        poll_interval_s = max(1, int(poll_interval_s))

        async def _spot_usdc() -> float:
            success, state = await self.get_spot_user_state(address)
            if not success:
                return 0.0
            for bal in state["balances"]:
                if bal["coin"] == "USDC":
                    return float(bal["total"])
            return 0.0

        async def _combined_usdc() -> float:
            spot, perp = await asyncio.gather(
                _spot_usdc(), self._core_perp_account_value(address)
            )
            return spot + perp

        initial = await _combined_usdc()
        target = initial + float(expected_increase) * 0.95
        self.logger.info(
            f"Waiting for Hyperliquid deposit. Initial USDC (spot+perp): "
            f"${initial:.2f}, target ≥ ${target:.2f} "
            f"(expecting +${expected_increase:.2f})."
        )

        deadline = time.monotonic() + timeout_s
        while True:
            current = await _combined_usdc()
            if current >= target:
                self.logger.info(
                    f"Hyperliquid deposit confirmed: USDC ${current:.2f} "
                    f"(+${current - initial:.2f}, expected +${expected_increase:.2f})"
                )
                return True, current
            if time.monotonic() >= deadline:
                self.logger.warning(
                    f"Hyperliquid deposit not confirmed after {timeout_s}s "
                    f"(spot+perp USDC ${current:.2f}, target ${target:.2f}). "
                    "Deposits typically credit in < 1 minute but can take longer."
                )
                return False, current
            await asyncio.sleep(poll_interval_s)

    async def get_user_withdrawals(
        self,
        address: str,
        from_timestamp_ms: int,
    ) -> tuple[bool, dict[str, float]]:
        try:
            data = get_info().user_non_funding_ledger_updates(
                to_checksum_address(address), int(from_timestamp_ms)
            )
            result = {}
            for update in sorted(data or [], key=lambda x: x.get("time", 0)):
                delta = update.get("delta") or {}
                if delta.get("type") == "withdraw":
                    tx_hash = update.get("hash")
                    usdc_amount = float(delta.get("usdc", 0))
                    if tx_hash:
                        result[tx_hash] = usdc_amount

            return True, result

        except Exception as exc:
            self.logger.error(f"Failed to get user withdrawals: {exc}")
            return False, {}

    async def wait_for_withdrawal(
        self,
        address: str,
        *,
        lookback_s: int = 5,
        max_poll_time_s: int = 30 * 60,
        poll_interval_s: int = 5,
    ) -> tuple[bool, dict[str, float]]:
        start_time_ms = time.time() * 1000
        iterations = int(max_poll_time_s / poll_interval_s) + 1

        for i in range(iterations, 0, -1):
            check_from_ms = start_time_ms - (lookback_s * 1000)
            success, withdrawals = await self.get_user_withdrawals(
                address, int(check_from_ms)
            )

            if success and withdrawals:
                self.logger.info(
                    f"Found {len(withdrawals)} withdrawal(s): {withdrawals}"
                )
                return True, withdrawals

            remaining_s = i * poll_interval_s
            self.logger.info(
                f"Waiting for withdrawal to appear on-chain... "
                f"{remaining_s}s remaining (withdrawals often take a few minutes)"
            )
            await asyncio.sleep(poll_interval_s)

        self.logger.warning(
            f"No withdrawal detected after {max_poll_time_s}s. "
            "The withdrawal may still be processing."
        )
        return False, {}

    async def send_usdc_to_bridge(
        self,
        amount: float,
        token_id: str = "usd-coin-arbitrum",
        *,
        address: str | None = None,
    ) -> tuple[bool, str]:
        if not self.sign_callback:
            return False, "sign_callback is required"

        sender = to_checksum_address(address or self.wallet_address)
        raw_amount = float_to_usd_int(float(amount))

        try:
            tx = await build_send_transaction(
                from_address=sender,
                to_address=HYPERLIQUID_BRIDGE,
                token_id=token_id,
                chain_id=42161,
                amount=int(raw_amount),
            )
        except TypeError:
            from wayfinder_paths.core.clients.TokenClient import TOKEN_CLIENT
            from wayfinder_paths.core.utils.evm_helpers import resolve_chain_id

            token = await TOKEN_CLIENT.get_token_details(token_id)
            chain_id = resolve_chain_id(token)
            if chain_id is None:
                return False, f"Could not resolve chain_id for token {token_id}"
            tx = await build_send_transaction(
                from_address=sender,
                to_address=HYPERLIQUID_BRIDGE,
                token_address=str(token["address"]),
                chain_id=int(chain_id),
                amount=int(raw_amount),
            )

        try:
            tx_hash = await send_transaction(
                tx, self.sign_callback, wait_for_receipt=True
            )
            return True, tx_hash
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    async def deposit_hlp(
        self,
        usd_amount: float,
        vault_address: str,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            action = {
                "type": "vaultTransfer",
                "vaultAddress": str(vault_address),
                "isDeposit": True,
                "usd": float_to_usd_int(float(usd_amount)),
            }
            result = await self._sign_and_broadcast_hypecore(
                action, self.wallet_address
            )
            success = result.get("status") == "ok"
            return success, result
        except Exception as exc:  # noqa: BLE001
            return False, {"error": str(exc)}

    async def withdraw_hlp(
        self,
        usd_amount: float,
        vault_address: str,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            action = {
                "type": "vaultTransfer",
                "vaultAddress": str(vault_address),
                "isDeposit": False,
                "usd": float_to_usd_int(float(usd_amount)),
            }
            result = await self._sign_and_broadcast_hypecore(
                action, self.wallet_address
            )
            success = result.get("status") == "ok"
            return success, result
        except Exception as exc:  # noqa: BLE001
            return False, {"error": str(exc)}

    async def get_hlp_status(
        self,
        vault_address: str,
        *,
        user_address: str | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        user = to_checksum_address(user_address or self.wallet_address).lower()
        now_ms = int(time.time() * 1000)

        try:
            equities = get_info().user_vault_equities(user)
            entry = next(
                (
                    vault
                    for vault in (equities or [])
                    if str(vault.get("vaultAddress") or "").lower()
                    == str(vault_address).lower()
                ),
                None,
            )

            equity = float((entry or {}).get("equity") or 0.0)
            locked_until = (entry or {}).get("lockedUntilTimestamp")
            locked_until_ms = int(locked_until or 0)
            if 0 < locked_until_ms < 1_000_000_000_000:
                locked_until_ms *= 1000

            wait_ms = max(0, locked_until_ms - now_ms)
            in_cooldown = wait_ms > 0
            withdrawable_now = 0.0 if in_cooldown else equity

            return True, {
                "equity": equity,
                "wait_ms": wait_ms,
                "lockup_until_ms": locked_until_ms or now_ms,
                "in_cooldown": in_cooldown,
                "withdrawable_now": withdrawable_now,
            }
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    async def get_hlp_wait_time_ms(
        self,
        vault_address: str,
        *,
        user_address: str | None = None,
    ) -> tuple[bool, int | str]:
        ok, status = await self.get_hlp_status(vault_address, user_address=user_address)
        if not ok or not isinstance(status, dict):
            return False, str(status)
        return True, int(status.get("wait_ms") or 0)

    async def get_hlp_apys(
        self,
        vault_address: str,
    ) -> tuple[bool, dict[str, float] | str]:
        try:
            details = await HYPERLIQUID_INFO_CLIENT.post(
                {"type": "vaultDetails", "vaultAddress": str(vault_address)}
            )
            account_value = float(
                details.get("accountValue") or details.get("vaultEquity") or 0.0
            )
            apr = details.get("apr")
            if apr is not None:
                apr_f = float(apr)
                return True, {
                    "apy7d": apr_f,
                    "apy30d": apr_f,
                    "pnl7d_pct": apr_f * (7 / 365) * 100,
                    "pnl30d_pct": apr_f * (30 / 365) * 100,
                }

            def _annualize(pnl: Any, days: int) -> tuple[float, float]:
                pnl_f = float(pnl or 0.0)
                if account_value <= 0:
                    return 0.0, 0.0
                pnl_pct = pnl_f / account_value
                apy = (1.0 + pnl_pct) ** (365.0 / float(days)) - 1.0
                return pnl_pct * 100.0, apy

            pnl7_pct, apy7 = _annualize(
                details.get("pnl7D") or details.get("weekPnl"), 7
            )
            pnl30_pct, apy30 = _annualize(
                details.get("pnl30D") or details.get("monthPnl"), 30
            )
            return True, {
                "apy7d": apy7,
                "apy30d": apy30,
                "pnl7d_pct": pnl7_pct,
                "pnl30d_pct": pnl30_pct,
            }
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    async def wait_for_usd_cash_increase(
        self,
        address: str,
        expected_increase: float,
        *,
        initial_cash: float | None = None,
        timeout_s: int = 180,
        poll_interval_s: int = 5,
    ) -> tuple[bool, float]:
        if initial_cash is None:
            ok, state = await self.get_user_state(address)
            if not ok or not isinstance(state, dict):
                initial = 0.0
            else:
                initial = self.get_perp_margin_amount(state)
        else:
            initial = float(initial_cash)

        iterations = max(1, int(timeout_s) // max(1, int(poll_interval_s)))
        current = initial
        for _ in range(iterations):
            ok, state = await self.get_user_state(address)
            if ok and isinstance(state, dict):
                current = self.get_perp_margin_amount(state)
                if current >= initial + (float(expected_increase) * 0.95):
                    return True, current
            await asyncio.sleep(max(1, int(poll_interval_s)))
        return False, current

    async def withdraw_from_hyperliquid(
        self,
        amount: float,
        *,
        destination: str | None = None,
        wait_for_completion: bool = False,
    ) -> tuple[bool, dict[str, Any] | str]:
        dest = to_checksum_address(destination or self.wallet_address)
        try:
            timestamp = get_timestamp_ms()
            action = {
                "type": "withdraw3",
                "destination": dest,
                "amount": str(float(amount)),
                "time": timestamp,
            }
            result = await self._sign_and_broadcast_user_action(
                action, WITHDRAW_SIGN_TYPES, "HyperliquidTransaction:Withdraw"
            )
            success = result.get("status") == "ok"
            if not success:
                return False, result
            if wait_for_completion:
                confirmed, withdrawals = await self.wait_for_withdrawal(dest)
                if not confirmed:
                    return (
                        False,
                        "Withdrawal initiated but not observed on-chain in time",
                    )
                return True, {"exchange": result, "withdrawals": withdrawals}
            return True, result
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)


def trailing_stop_pct_wire(pct: float) -> str:
    """`1.5` -> `"1.5%"`: HL's percent string, at most 3 decimals."""
    value = Decimal(str(pct)).quantize(Decimal("0.001"), rounding=ROUND_DOWN)
    if value <= 0 or value >= 100:
        raise ValueError("retracement_pct must be between 0 and 100")
    text = format(value.normalize(), "f")
    return f"{text}%"


def trailing_stop_oid(result: Any) -> int | None:
    """The placed order's id, or None for any rejection. HL answers
    `{"status": "ok", "response": {"data": {"oid": N}}}` on success, a
    `data.error` for order-level rejections, and `{"status": "err",
    "response": "<message>"}` (a string) for invalid actions."""
    if not isinstance(result, dict) or result.get("status") != "ok":
        return None
    response = result.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    oid = data.get("oid") if isinstance(data, dict) else None
    return oid if isinstance(oid, int) else None


def trailing_stop_action(
    *,
    asset_id: int,
    is_buy: bool,
    size_wire: str,
    reduce_only: bool,
    retracement: dict[str, str],
    activation_px: str | None,
) -> dict[str, Any]:
    """The `trailingStop` action exactly as HL hashes it: this key order, and
    `activationPx` kept as null (not dropped) when unset."""
    return {
        "type": "trailingStop",
        "asset": asset_id,
        "isBuy": is_buy,
        "sz": size_wire,
        "reduceOnly": reduce_only,
        "retracement": retracement,
        "activationPx": activation_px,
    }
