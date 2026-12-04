# When to Call Tereno — and When to Skip

| Wayfinder Strategy Context | Capability | Chain Scope | Indicative Price (Hit → Miss) | Use When |
|---|---|---|---:|---|
| `polymarket_adapter` order or cross-venue arb | `prediction.evidence` (`POST`) | Off-chain / multi-venue | `$0.01` → `$0.05` | Ambiguous resolution text, UMA dispute risk, 50-50 emergency clauses, or Kalshi divergence |
| Protocol / stablecoin / RWA counterparty check | `entity.evidence` (`POST`) | Off-chain / multi-venue | `$0.01` → `$0.06` | Mandatory OFAC/UK/EU/UN sanctions, GLEIF LEI, SEC EDGAR filings, corporate parent/subsidiary relations |
| Base DEX entry (`aerodrome_adapter`, `uniswap_adapter`) | `token.launch.guard` (`GET`) | Base (`eip155:8453`) | `$0.02` → `$0.07` | New or long-tail Base token needing live `eth_call` buy+sell exit simulation and LP lock check |
| Base token holder distribution | `token.holders.guard` (`GET`) | Base (`eip155:8453`) | `$0.01` → `$0.04` | Checking top-10 concentration and deployer-funded Sybil/cabal clusters |
| Unfamiliar Base contract or upgradeable proxy | `contract.guard` (`GET`) | Base (`eip155:8453`) | `$0.01` → `$0.03` | Deterministic EIP-1967 proxy/pause/trap-selector check with `validUntilBlock` |

## Skip Rules

1. Skip for canonical assets (`USDC`, `WETH`, `WBTC`, `ARB`, `cbBTC`) on whitelisted adapters.
2. Skip `chain.snapshot` whenever Wayfinder's RPC (`strategy.rpc_urls` or proxy RPC) is available.
3. Skip Base-scoped onchain guards for Arbitrum-only addresses unless `GET /api/v1/capabilities` explicitly lists Arbitrum support.
4. Reuse an existing session verdict while `current_block <= validUntilBlock` and `now < expiresAt`.
