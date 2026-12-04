"""Optional, zero-dependency Tereno pre-execution verification example for Wayfinder strategies.

Demonstrates:
1. Checking a free price/cache quote (`GET /api/v1/quotes`) against a local spending cap.
2. Calling Tereno's hosted Streamable HTTP MCP endpoint (`prediction_evidence` or `entity_evidence`)
   using either the 1 free daily MCP check per IP or an optional `TERENO_API_KEY` (`trno_live_...`).
3. Enforcing bounded verdict branching (`allow` / `review` / `block`) and `limitations`.

No additional Python dependencies are required (stdlib only).
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any

TERENO_BASE_URL = os.environ.get("TERENO_BASE_URL", "https://www.tereno.xyz").rstrip("/")
TERENO_API_KEY = os.environ.get("TERENO_API_KEY", "").strip()
DEFAULT_MAX_PRICE_USD = float(os.environ.get("TERENO_MAX_PRICE_USD", "0.10"))


def quote_capability(capability: str, wallet: str, **params: str) -> dict[str, Any]:
    """Fetch a free preflight price and cache-status quote before spending."""
    query = {"capability": capability, "wallet": wallet, "via": "wayfinder", **params}
    url = f"{TERENO_BASE_URL}/api/v1/quotes?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "wayfinder-paths-tereno-preflight/1.0",
            "X-Tereno-Skill": "tereno-defi-intelligence",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_mcp_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Invoke a Tereno MCP tool over Streamable HTTP (1 free check/day/IP or prepaid key)."""
    url = f"{TERENO_BASE_URL}/api/mcp?via=wayfinder"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "wayfinder-paths-tereno-preflight/1.0",
        "X-Tereno-Skill": "tereno-defi-intelligence",
    }
    if TERENO_API_KEY:
        headers["x-tereno-api-key"] = TERENO_API_KEY

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8").strip()

    # Streamable HTTP MCP may respond with JSON or SSE `data: {...}` frames.
    if raw.startswith("data:"):
        for line in raw.splitlines():
            if line.startswith("data:"):
                raw = line[len("data:") :].strip()
                break
    return json.loads(raw)


def evaluate_policy_gate(verdict_payload: dict[str, Any]) -> str:
    """Translate a Tereno bounded verdict into a conservative execution decision."""
    verdict = str(verdict_payload.get("verdict", "review")).lower()
    if verdict == "block":
        return "ABORT"
    if verdict == "review":
        return "ESCALATE_FOR_REVIEW"
    if verdict == "allow":
        return "PROCEED_WITHIN_LIMITATIONS"
    return "ESCALATE_FOR_REVIEW"


if __name__ == "__main__":
    sample_wallet = os.environ.get(
        "WAYFINDER_WALLET_ADDRESS",
        "0x0000000000000000000000000000000000000001",
    )
    question = os.environ.get(
        "TERENO_SAMPLE_QUESTION",
        "Will the Federal Reserve cut rates at the December 2026 FOMC meeting?",
    )

    quote = quote_capability(
        "prediction.evidence",
        wallet=sample_wallet,
        question=question,
        market="cross-venue",
    )
    quoted_price = float(quote.get("priceUsd", 0))
    print(
        f"[quote] capability=prediction.evidence cacheStatus={quote.get('cacheStatus')} "
        f"priceUsd=${quoted_price:.4f} (cap=${DEFAULT_MAX_PRICE_USD:.4f})"
    )
    if quoted_price > DEFAULT_MAX_PRICE_USD:
        raise SystemExit(
            f"Aborted: quoted price ${quoted_price:.4f} exceeds cap ${DEFAULT_MAX_PRICE_USD:.4f}"
        )

    print("To run a live check (uses 1 free daily MCP check or TERENO_API_KEY), call:")
    print('  call_mcp_tool("prediction_evidence", {"question": ..., "market": "cross-venue"})')
