---
name: using-tereno-preflight
description: Optional pre-execution risk intelligence via Tereno Remote HTTP MCP (Polymarket/Kalshi oracle rule auditing, mandatory OFAC/UK/EU/UN entity sanctions screening, and Base contract/token exit & cabal checks) before executing Wayfinder strategies.
metadata:
  tags: wayfinder, tereno, preflight, risk, polymarket, kalshi, base, sanctions, mcp, x402
---

## When to use

Use this optional skill before committing capital when local RPC or market APIs are not enough:
- **Before placing a Polymarket order (`using-polymarket-adapter`):** audit UMA Optimistic Oracle dispute risk, emergency 50-50/cancellation clauses, or Kalshi cross-venue rule divergence via `prediction_evidence`.
- **Before onboarding a counterparty, RWA/stablecoin issuer, or unfamiliar protocol:** verify GLEIF LEI, SEC EDGAR filings, and mandatory OFAC/UK/EU/UN sanctions completeness via `entity_evidence`.
- **Before interacting with an unfamiliar or newly launched Base token/contract (`using-aerodrome-adapter`, `using-uniswap-adapter` on Base):** verify EIP-1967 proxy/pause/trap selectors (`contract_guard`), buy+sell exit simulation (`token_launch_guard`), or deployer-funded holder clusters (`token_holders_guard`).

Do **not** call Tereno for canonical blue-chip swaps (`USDC`/`WETH`/`WBTC`) on whitelisted routers, for basic RPC reads (`eth_getBlockNumber`, balances), or for Arbitrum-only contract addresses on Base-scoped onchain guards.

## How to use

- `examples/tereno-preflight/mcp.example.json` — Remote HTTP MCP snippet (`https://www.tereno.xyz/api/mcp?via=wayfinder`)
- `examples/tereno-preflight/tereno_preflight_example.py` — Zero-dependency Python preflight example (quote check + verdict gate)
- [rules/when-to-call-and-skip.md](rules/when-to-call-and-skip.md) — Capability selection matrix and skip criteria
- [rules/mcp-and-spending-policy.md](rules/mcp-and-spending-policy.md) — Free daily MCP check (1/day/IP), prepaid keys, spending caps, and staleness rules
