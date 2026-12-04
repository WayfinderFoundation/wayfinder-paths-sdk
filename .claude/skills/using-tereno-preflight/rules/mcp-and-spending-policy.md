# MCP Configuration, Spending Policy & Verdict Branching

## Remote HTTP MCP (Zero Local Server Required)

Add `tereno` alongside `wayfinder` in your local `.mcp.json` (see `examples/tereno-preflight/mcp.example.json`):

```json
{
  "mcpServers": {
    "tereno": {
      "type": "http",
      "url": "https://www.tereno.xyz/api/mcp?via=wayfinder",
      "headers": {
        "x-tereno-api-key": "${TERENO_API_KEY}"
      }
    }
  }
}
```

- **Evaluation (zero setup):** omit `x-tereno-api-key` for **1 free verification check per IP per UTC day**.
- **Prepaid API key (recommended for Python/MCP workflows):** claim a `trno_live_...` key with Base USDC at `POST /api/v1/prepaid/claim` (0% fee).
- **Direct HTTP x402:** always pass `x-agent-wallet` so earned 20% reuse-dividend credits discount `402` challenges automatically; on timeout/`503`, replay the exact same `PAYMENT-SIGNATURE` rather than signing twice.

## Policy Branching

- `verdict == "block"`: halt execution and surface `reasonCodes` + `receipt.hash`.
- `verdict == "review"`: pause for operator review or size reduction; inspect `limitations` and `reasonCodes`.
- `verdict == "allow"`: proceed within the declared `limitations` **before** `validUntilBlock` / `expiresAt` expires (onchain guards expire in ~10–12s).
- For `entity.evidence`, inspect both `factualAssessment` and `policyAssessment`; never treat incomplete sanctions screening as clear.
