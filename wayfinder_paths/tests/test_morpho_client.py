from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from wayfinder_paths.core.clients.MorphoClient import MorphoClient


@pytest.mark.asyncio
async def test_core_discovery_reads_deployments_only():
    # Morpho removed `PublicAllocator.address`; asking for it is a 400 that
    # took core discovery down with it. Arc's row never had an allocator.
    core = "0x34CD04070dD72b14E241112F6d83812Df5Af7fCD"
    payload = {
        "morphoBlues": {
            "items": [{"address": core, "chain": {"id": 5042, "network": "arc"}}]
        }
    }
    client = MorphoClient()
    with patch.object(client, "_post", AsyncMock(return_value=payload)) as post:
        assert await client.get_morpho_address(chain_id=5042) == core
        assert (await client.get_morpho_by_chain())[5042] == {
            "network": "arc",
            "morpho": core,
        }
    query = post.await_args.kwargs["query"]
    assert "morphoBlues" in query
    assert "publicAllocators" not in query


@pytest.mark.asyncio
async def test_queries_do_not_ask_for_fields_the_api_removed():
    # Removed upstream by December 2026: PublicAllocator.address,
    # MarketHistory.price, Vault.featured and VaultV2.type. One unknown field
    # fails the whole query with HTTP 400.
    market = {"marketById": {"marketId": "0x1", "historicalState": {}}}
    page = {"items": [], "pageInfo": {"count": 0, "countTotal": 0}}
    payloads = {
        "marketById": market,
        "vaults": {"vaults": page},
        "vaultByAddress": {"vaultByAddress": {"address": "0x2"}},
        "vaultV2s": {"vaultV2s": page},
        "vaultV2ByAddress": {"vaultV2ByAddress": {"address": "0x3"}},
    }
    sent: list[str] = []

    async def post(*, query: str, variables=None):
        sent.append(query)
        root = next(name for name in payloads if f" {name}(" in query)
        return payloads[root]

    client = MorphoClient()
    with patch.object(client, "_post", new=post):
        await client.get_market_by_unique_key(unique_key="0x1", chain_id=8453)
        await client.get_market_history(unique_key="0x1", chain_id=8453)
        await client.get_all_vaults(chain_id=8453)
        await client.get_vault_by_address(address="0x2", chain_id=8453)
        await client.get_all_vault_v2s(chain_id=8453)
        await client.get_vault_v2_by_address(address="0x3", chain_id=8453)

    market_query, history_query, vaults, vault, v2s, v2 = sent
    assert "publicAllocatorSharedLiquidity" in market_query
    assert "publicAllocator {" not in market_query
    assert "price { x y }" not in history_query
    for query in (vaults, vault):
        assert "featured" not in query
    for query in (v2s, v2):
        # `adapters { items { address type } }` and `warnings { type level }`
        # are other types' fields and still exist.
        assert "address\n" in query and "\n              type\n" not in query
        assert "\n            type\n" not in query


def _http_400(body: dict) -> MagicMock:
    """A mocked httpx response that raises HTTPStatusError(400) on raise_for_status."""
    resp = MagicMock()
    resp.status_code = 400
    resp.json.return_value = body
    resp.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError("400", request=MagicMock(), response=resp)
    )
    return resp


def _ok(data: dict) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"data": data}
    return resp


@pytest.mark.asyncio
async def test_market_id_lookup_requires_chain_id():
    client = MorphoClient(graphql_url="https://example.com/graphql")

    with pytest.raises(ValueError, match="chain_id is required"):
        await client.get_market_by_unique_key(unique_key="0xabc")

    with pytest.raises(ValueError, match="chain_id is required"):
        await client.get_market_history(unique_key="0xabc")

    with pytest.raises(ValueError, match="chain_id is required"):
        await client.get_vault_v2_by_address(address="0xabc")


@pytest.mark.asyncio
async def test_post_retries_retryable_graphql_errors():
    client = MorphoClient(graphql_url="https://example.com/graphql")
    client._ensure_client = AsyncMock()
    client._reset_client = AsyncMock()

    error_response = MagicMock()
    error_response.raise_for_status = MagicMock()
    error_response.json.return_value = {"errors": [{"status": "INTERNAL_SERVER_ERROR"}]}

    success_response = MagicMock()
    success_response.raise_for_status = MagicMock()
    success_response.json.return_value = {"data": {"markets": {"items": []}}}

    client.client = MagicMock(
        post=AsyncMock(side_effect=[error_response, success_response])
    )

    with patch(
        "wayfinder_paths.core.clients.MorphoClient.asyncio.sleep",
        new=AsyncMock(),
    ):
        payload = await client._post(
            query="query Markets { markets { items { marketId } } }"
        )

    assert payload == {"markets": {"items": []}}
    assert client.client.post.await_count == 2
    client._reset_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_retries_transient_400():
    """Morpho returns 400 under rate/load; a non-validation 400 should be retried."""
    client = MorphoClient(graphql_url="https://example.com/graphql")
    client._ensure_client = AsyncMock()
    client._reset_client = AsyncMock()

    transient = _http_400({"errors": [{"message": "rate limited, try again"}]})
    success = _ok({"markets": {"items": []}})
    client.client = MagicMock(post=AsyncMock(side_effect=[transient, success]))

    with patch(
        "wayfinder_paths.core.clients.MorphoClient.asyncio.sleep", new=AsyncMock()
    ):
        payload = await client._post(query="query { markets { items { marketId } } }")

    assert payload == {"markets": {"items": []}}
    assert client.client.post.await_count == 2


@pytest.mark.asyncio
async def test_post_fails_fast_on_validation_400():
    """A 400 caused by an invalid query must NOT be retried -- it would never succeed."""
    client = MorphoClient(graphql_url="https://example.com/graphql")
    client._ensure_client = AsyncMock()
    client._reset_client = AsyncMock()

    validation = _http_400(
        {
            "errors": [
                {
                    "message": 'Cannot query field "uniqueKey" on type "Market".',
                    "status": "GRAPHQL_VALIDATION_FAILED",
                }
            ]
        }
    )
    client.client = MagicMock(post=AsyncMock(side_effect=[validation]))

    with patch(
        "wayfinder_paths.core.clients.MorphoClient.asyncio.sleep", new=AsyncMock()
    ):
        with pytest.raises(httpx.HTTPStatusError):
            await client._post(query="query { markets { items { uniqueKey } } }")

    assert client.client.post.await_count == 1
