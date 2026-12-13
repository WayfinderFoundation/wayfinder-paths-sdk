"""Wayfinder Paths MCP server (FastMCP).

Run locally (via Claude Code .mcp.json):
  poetry run python -m wayfinder_paths.mcp.server

All MCP exports are registered as tools. Resources were nuked because opencode
does not auto-pull resources into model context; the agent only sees them via
the `read_resource` wrapper, which adds a redundant indirection. Plain tools
land in the model's tool spec on every turn.

Every tool is named `{namespace}_{name}` so opencode's per-agent `tools`
allowlist can use one glob (`wayfinder_<namespace>_*: true`) per namespace
to scope a persona's surface.

Namespaces:
  - shells       instance ↔ frontend bridge (chart workspace, annotations, notify, ui ctx)
  - flop         FLOP network inference from the user's own FLOP account
  - research     alpha-lab, delta-lab, DeFiLlama, Goldsky, social/sentiment
  - hyperliquid  HL perp/spot/HIP-3/HIP-4 reads + writes
  - onchain      token resolution, swaps, sends, wallet activity
  - polymarket   prediction markets reads + writes
  - sports       provider-agnostic sports data + betting backtests (backend-mediated)
  - contracts    contract compile/deploy/call/abi
  - quant        hidden deterministic analytics for the quant worker
  - core         cross-persona tools every subagent should allowlist
                 (discovery, wallet reads, web search/fetch, run_script, runner)
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal

from loguru import logger
from mcp.server.fastmcp import FastMCP

from wayfinder_paths.core.api_origin import UntrustedApiOriginError
from wayfinder_paths.core.clients.WayfinderClient import close_async_clients
from wayfinder_paths.core.config import (
    get_api_base_url,
    get_paths_api_base_url,
    is_opencode_instance,
)
from wayfinder_paths.mcp.tools.alpha_lab import (
    research_get_alpha_types,
    research_search_alpha,
)
from wayfinder_paths.mcp.tools.contracts import (
    contracts_compile,
    contracts_deploy,
    contracts_get,
    contracts_list,
)
from wayfinder_paths.mcp.tools.defillama_free import research_defillama_free
from wayfinder_paths.mcp.tools.delta_lab import (
    research_get_asset_basis_info,
    research_get_basis_apy_sources,
    research_get_basis_symbols,
    research_get_delta_lab_pendle_market,
    research_get_top_apy,
    research_search_borrow_routes,
    research_search_delta_lab_assets,
    research_search_delta_lab_instruments,
    research_search_delta_lab_markets,
    research_search_lending,
    research_search_perp,
    research_search_price,
)
from wayfinder_paths.mcp.tools.discovery import core_get_adapters_and_strategies
from wayfinder_paths.mcp.tools.evm_contract import (
    contracts_call,
    contracts_execute,
)
from wayfinder_paths.mcp.tools.execute import onchain_send, onchain_swap
from wayfinder_paths.mcp.tools.flop import (
    flop_activity,
    flop_connect,
    flop_estimate,
    flop_faucet,
    flop_infer,
    flop_models,
    flop_recover,
    flop_status,
    flop_subagent,
)
from wayfinder_paths.mcp.tools.goldsky_direct import (
    research_goldsky_graphql,
    research_goldsky_schema,
    research_goldsky_search,
)
from wayfinder_paths.mcp.tools.hyperliquid import (
    hyperliquid_cancel_order,
    hyperliquid_deposit_usdc,
    hyperliquid_get_candles,
    hyperliquid_get_funding_history,
    hyperliquid_get_state,
    hyperliquid_get_trade_asset,
    hyperliquid_place_limit_order,
    hyperliquid_place_market_order,
    hyperliquid_place_trailing_stop,
    hyperliquid_place_trigger_order,
    hyperliquid_search_hip4,
    hyperliquid_search_market,
    hyperliquid_search_mid_prices,
    hyperliquid_update_leverage,
    hyperliquid_withdraw_usdc,
)
from wayfinder_paths.mcp.tools.instance_state import (
    visual_add_workspace_chart_annotation,
    visual_add_workspace_chart_overlay,
    visual_add_workspace_chart_series,
    visual_clear_chart_workspace,
    visual_create_chart,
    visual_get_frontend_context,
    visual_import_chart_spec,
    visual_preview_series,
    visual_search_chart_series,
    visual_set_active_chart,
    visual_set_active_market,
    visual_set_chart_indicators,
)
from wayfinder_paths.mcp.tools.notify import notification_send
from wayfinder_paths.mcp.tools.onchain_orders import (
    onchain_cancel_order,
    onchain_list_orders,
    onchain_place_order,
)
from wayfinder_paths.mcp.tools.pattern_match import (
    quant_pattern_match,
    quant_pattern_match_ccxt_proxy,
)
from wayfinder_paths.mcp.tools.polymarket import (
    polymarket_cancel_order,
    polymarket_deposit_pusd,
    polymarket_get_state,
    polymarket_place_limit_order,
    polymarket_place_market_order,
    polymarket_read,
    polymarket_redeem_positions,
    polymarket_withdraw_pusd,
)
from wayfinder_paths.mcp.tools.quotes import onchain_quote_swap
from wayfinder_paths.mcp.tools.research_gateway import (
    core_web_fetch,
    core_web_search,
    research_crypto_sentiment,
    research_social_x_search,
)
from wayfinder_paths.mcp.tools.run_script import core_run_script
from wayfinder_paths.mcp.tools.runner import core_runner, core_runner_status
from wayfinder_paths.mcp.tools.sports import (
    sports_backtest_state,
    sports_provider,
    sports_snapshot,
)
from wayfinder_paths.mcp.tools.strategies import core_run_strategy
from wayfinder_paths.mcp.tools.tokens import (
    onchain_fuzzy_search_tokens,
    onchain_get_gas_token,
    onchain_get_settlement_assets,
    onchain_list_tokens,
    onchain_resolve_token,
    onchain_token_holder_intel,
)
from wayfinder_paths.mcp.tools.wallets import (
    core_get_wallets,
    core_wallets,
    onchain_get_wallet_activity,
)
from wayfinder_paths.paths.heartbeat import maybe_heartbeat_installed_paths

MCPTransport = Literal["stdio", "sse", "streamable-http"]


@asynccontextmanager
async def _client_lifespan(_mcp: FastMCP) -> AsyncIterator[dict[str, Any]]:
    try:
        yield {}
    finally:
        await close_async_clients()


def build_mcp(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> FastMCP:
    mcp = FastMCP("wayfinder", host=host, port=port, lifespan=_client_lifespan)

    # ─── contracts_* ───────────────────────────────────────────────────
    mcp.tool()(contracts_list)
    mcp.tool()(contracts_get)
    mcp.tool()(contracts_compile)
    mcp.tool()(contracts_call)
    mcp.tool()(contracts_deploy)
    mcp.tool()(contracts_execute)

    # ─── core_* (cross-persona — every subagent should allowlist these) ─
    mcp.tool()(core_get_adapters_and_strategies)
    mcp.tool()(core_get_wallets)
    mcp.tool()(core_wallets)
    mcp.tool()(core_web_search)
    mcp.tool()(core_web_fetch)
    mcp.tool()(core_run_script)
    mcp.tool()(core_run_strategy)
    mcp.tool()(core_runner_status)
    mcp.tool()(core_runner)

    # ─── quant_* (hidden quant-worker analytics) ──────────────────────
    mcp.tool()(quant_pattern_match)
    mcp.tool()(quant_pattern_match_ccxt_proxy)

    # ─── hyperliquid_* ─────────────────────────────────────────────────
    # Coin naming reference: /using-hyperliquid-adapter/rules/coin-naming.md.
    mcp.tool()(hyperliquid_get_state)
    mcp.tool()(hyperliquid_get_trade_asset)
    mcp.tool()(hyperliquid_search_market)
    mcp.tool()(hyperliquid_search_hip4)
    mcp.tool()(hyperliquid_search_mid_prices)
    mcp.tool()(hyperliquid_get_candles)
    mcp.tool()(hyperliquid_get_funding_history)
    mcp.tool()(hyperliquid_place_market_order)
    mcp.tool()(hyperliquid_place_limit_order)
    mcp.tool()(hyperliquid_place_trigger_order)
    mcp.tool()(hyperliquid_place_trailing_stop)
    mcp.tool()(hyperliquid_cancel_order)
    mcp.tool()(hyperliquid_update_leverage)
    mcp.tool()(hyperliquid_deposit_usdc)
    mcp.tool()(hyperliquid_withdraw_usdc)

    # ─── onchain_* ─────────────────────────────────────────────────────
    mcp.tool()(onchain_get_wallet_activity)
    mcp.tool()(onchain_resolve_token)
    mcp.tool()(onchain_get_gas_token)
    mcp.tool()(onchain_get_settlement_assets)
    mcp.tool()(onchain_fuzzy_search_tokens)
    mcp.tool()(onchain_list_tokens)
    mcp.tool()(onchain_token_holder_intel)
    mcp.tool()(onchain_quote_swap)
    mcp.tool()(onchain_swap)
    mcp.tool()(onchain_send)
    mcp.tool()(onchain_place_order)
    mcp.tool()(onchain_cancel_order)
    mcp.tool()(onchain_list_orders)

    # ─── polymarket_* ──────────────────────────────────────────────────
    mcp.tool()(polymarket_read)
    mcp.tool()(polymarket_get_state)
    mcp.tool()(polymarket_place_market_order)
    mcp.tool()(polymarket_place_limit_order)
    mcp.tool()(polymarket_cancel_order)
    mcp.tool()(polymarket_deposit_pusd)
    mcp.tool()(polymarket_withdraw_pusd)
    mcp.tool()(polymarket_redeem_positions)

    # ─── research_* ────────────────────────────────────────────────────
    # Bulk / time-series delta-lab lives in DELTA_LAB_CLIENT (Python), not MCP —
    # see the /using-delta-lab skill.
    mcp.tool()(research_crypto_sentiment)
    mcp.tool()(research_social_x_search)
    mcp.tool()(research_defillama_free)
    mcp.tool()(research_goldsky_graphql)
    mcp.tool()(research_goldsky_search)
    mcp.tool()(research_goldsky_schema)
    mcp.tool()(research_get_alpha_types)
    mcp.tool()(research_search_alpha)
    mcp.tool()(research_get_basis_symbols)
    mcp.tool()(research_get_basis_apy_sources)
    mcp.tool()(research_get_top_apy)
    mcp.tool()(research_get_asset_basis_info)
    mcp.tool()(research_search_delta_lab_assets)
    mcp.tool()(research_search_delta_lab_markets)
    mcp.tool()(research_search_delta_lab_instruments)
    mcp.tool()(research_get_delta_lab_pendle_market)
    mcp.tool()(research_search_price)
    mcp.tool()(research_search_lending)
    mcp.tool()(research_search_perp)
    mcp.tool()(research_search_borrow_routes)

    # ─── sports_* (provider-agnostic; provider key stays backend-side) ──
    # snapshot + backtest_state are the primary's surface; provider is the full
    # facade and is permission-gated to the hidden wayfinder-sports subagent.
    mcp.tool()(sports_snapshot)
    mcp.tool()(sports_backtest_state)
    mcp.tool()(sports_provider)

    # ─── visual_* + notification_send (opencode-only) ─────────────────
    if is_opencode_instance():
        mcp.tool()(visual_get_frontend_context)
        mcp.tool()(visual_search_chart_series)
        mcp.tool()(visual_set_active_market)
        mcp.tool()(visual_preview_series)
        mcp.tool()(visual_create_chart)
        mcp.tool()(visual_import_chart_spec)
        mcp.tool()(visual_set_active_chart)
        mcp.tool()(visual_add_workspace_chart_series)
        mcp.tool()(visual_add_workspace_chart_annotation)
        mcp.tool()(visual_add_workspace_chart_overlay)
        mcp.tool()(visual_set_chart_indicators)
        mcp.tool()(visual_clear_chart_workspace)
        mcp.tool()(notification_send)

        # ─── flop_* (FLOP network; the key is a Privy-held agent wallet, so
        # these only work on an instance) ───────────────────────────────
        mcp.tool()(flop_status)
        mcp.tool()(flop_connect)
        mcp.tool()(flop_models)
        mcp.tool()(flop_estimate)
        mcp.tool()(flop_infer)
        mcp.tool()(flop_faucet)
        mcp.tool()(flop_activity)
        mcp.tool()(flop_subagent)
        mcp.tool()(flop_recover)

    return mcp


mcp = build_mcp()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--host",
        default=os.environ.get("WAYFINDER_MCP_HOST", "127.0.0.1"),
    )
    parser.add_argument(
        "--port",
        default=int(os.environ.get("WAYFINDER_MCP_PORT", "8000")),
        type=int,
    )
    parser.add_argument(
        "--transport",
        default=os.environ.get("WAYFINDER_MCP_TRANSPORT", "stdio"),
        choices=["stdio", "sse", "streamable-http"],
    )
    return parser.parse_args(argv)


def report_refused_api_url() -> str | None:
    """Log a refused API URL once at startup; return the message, if any.

    The server still starts: tools that need the API return the same message as
    an ``invalid_api_url`` error, and tools that do not keep working.
    """
    try:
        get_api_base_url()
        get_paths_api_base_url()
    except UntrustedApiOriginError as exc:
        logger.error("{}", exc)
        return str(exc)
    return None


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    report_refused_api_url()
    maybe_heartbeat_installed_paths(trigger="mcp-server")
    build_mcp(host=args.host, port=args.port).run(
        transport=args.transport,
    )


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        if "asyncio.run()" in str(exc) and asyncio.get_event_loop().is_running():
            main()
        else:
            raise
