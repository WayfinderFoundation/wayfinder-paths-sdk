# Configuration Guide

This guide explains how to configure Wayfinder Paths for local development and testing.

## Quick Setup

```bash
# One-command setup (installs Poetry + deps, prompts for your Wayfinder API key, updates .mcp.json)
python3 scripts/setup.py

# Or: deterministic wallets from a generated mnemonic (saved to config.json)
python3 scripts/setup.py --mnemonic

# Remote two-stage setup (stage 1 installs deps + writes config.json)
python3 scripts/remote_setup_stage1.py --api-key wk_...
# Stage 2 option A (recommended): generate + persist a mnemonic (prints once)
python3 scripts/remote_setup_stage2.py --mnemonic
# Stage 2 option B: load mnemonic from file (avoids shell history)
python3 scripts/remote_setup_stage2.py --mnemonic-file /path/to/mnemonic.txt

# Run a strategy
poetry run python -m wayfinder_paths.run_strategy stablecoin_yield_strategy --action status --config config.json
```

## Configuration File Structure

The `config.json` file has three main sections:

```json
{
  "system": {
    "api_base_url": "https://api.wayfinder.ai",
    "api_key": "sk_live_..."
  },
  "strategy": {
    "rpc_urls": {
      "1": "https://eth.llamarpc.com",
      "8453": "https://mainnet.base.org",
      "42161": "https://arb1.arbitrum.io/rpc"
    }
  },
  "wallet_mnemonic": "abandon ...",
  "wallets": [
    {
      "label": "main",
      "address": "0x...",
      "private_key_hex": "0x..."
    },
    {
      "label": "stablecoin_yield_strategy",
      "address": "0x...",
      "private_key_hex": "0x..."
    }
  ]
}
```

## System Configuration

| Field | Required | Description |
|-------|----------|-------------|
| `api_key` | Yes | Wayfinder API key (sent as `X-API-KEY` header) |
| `api_base_url` | No | API endpoint (default: `https://wayfinder.ai/api/v1`) |
| `etherscan_api_key` | No | Etherscan V2 API key (used for Solidity contract verification) |
| `flop` | No | FLOP Testnet settings: `miners` (map of miner address to `{"endpoint": <HTTPS session endpoint>, "model": <model slug it serves>}`, for inference bought from your own FLOP account), `per_call_flop` (default `5`), `daily_flop` (default `50`), `rpc_url` |
| `polymarket_builder_code` | No | Optional Polymarket v2 builder code for order attribution / builder rewards when builder support is enabled |

The API key is automatically loaded and included in all API requests (including Gorlami dry-runs). You don't need to pass it explicitly to strategies or clients.

`system.etherscan_api_key` is optional — it is only used when deploying contracts with `verify=true` (deploy still succeeds without it).

`system.flop` is optional and only used on a Shell. FLOP Testnet has no hosted gateway, so `flop_infer` runs a direct session with a miner: one from `system.flop.miners` when that is set, otherwise one from Wayfinder's list of Testnet miners. With neither it returns `flop_no_miner_endpoint`. `FLOP_MINER_ADDRESS`, `FLOP_MINER_ENDPOINT` and `FLOP_MINER_MODEL` set one miner from the environment.

Give each configured miner the model it serves:

```json
{
  "system": {
    "flop": {
      "miners": {
        "<miner FLOP address>": {
          "endpoint": "https://miner.example",
          "model": "qwen/qwen3-8b"
        }
      }
    }
  }
}
```

A miner does not acknowledge a session for a model it does not serve, and the escrow then stays locked until the channel expires (about two minutes, after which it is reclaimed automatically). So a session is only opened with the model a miner says it serves. The older form, an endpoint string with no model (`{"<address>": "https://..."}`), is still accepted, but such a miner is used only by calls that name a model (`flop_infer(model=...)`), at the caller's risk that the miner serves it; the recurring spend job never uses it.

Channels a session could not close (the miner never acknowledged, the process stopped mid-session) are recorded under `.wayfinder/flop/` before each channel is opened and reclaimed once the chain allows: at the start of the next `flop_infer`, in the hourly `flop-faucet` job, or with `flop_recover`. `flop_status` shows the locked escrow and when it returns. A miner that fails a session is skipped for 6 hours (12, then at most 24, if it keeps failing); miners that recently served this box are tried first.

## Strategy Configuration

The `strategy` section contains strategy-specific settings:

| Field | Description |
|-------|-------------|
| `rpc_urls` | Map of chain IDs to RPC endpoints |

### RPC URLs

This repo ships with example RPC endpoints in `config.example.json` for common chains (Ethereum/Base/Arbitrum/etc). These are primarily public endpoints and may rate limit under load.

Override them in your `config.json` with your own provider(s) if needed:

```json
{
  "strategy": {
    "rpc_urls": {
      "1": "https://your-ethereum-rpc.com",
      "8453": "https://your-base-rpc.com"
    }
  }
}
```

Notes:

- If `strategy.rpc_urls` is not set for a chain, `web3_from_chain_id(...)` defaults to the Wayfinder proxy RPC at `${system.api_base_url}/blockchain/rpc/<chain_id>/` (requires `api_key`).
- If you provide a list, `web3_from_chain_id(...)` uses the first entry for reads; put your best RPC first.
- If a script appears to be using a public RPC, print `resolve_config_path()` and `get_rpc_urls()` to confirm which config file was loaded.

## Wallet Configuration

Optional: you can add a `wallet_mnemonic` (BIP-39) to deterministically derive wallets using MetaMask's default derivation path (`m/44'/60'/0'/0/N`) when generating local dev wallets.
Newly generated mnemonics are 12 words by default.

**Local wallets** are stored in the `wallets` array in `config.json`:

| Field | Description |
|-------|-------------|
| `label` | Wallet identifier (e.g., `"main"`, `"stablecoin_yield_strategy"`) |
| `address` | Ethereum address |
| `private_key_hex` | Private key (hex format with `0x` prefix) |

**Remote wallets** (Privy server wallets) are fetched automatically from the vault backend when `system.api_key` is configured. They don't require `private_key_hex` — signing happens via API. Create them with `create_remote_wallet(label="my_agent")` or `make_wallets.py --remote`.

Both wallet types work transparently with `get_wallet_signing_callback(label)` and `get_adapter()`.

### Wallet Lookup

The system automatically matches wallets to strategies by label:

1. **Main wallet**: Wallet with `label: "main"`
2. **Strategy wallet**: Wallet with label matching the strategy directory name

For example, when running `stablecoin_yield_strategy`, the system looks for:
- Main wallet: `wallets[].label == "main"`
- Strategy wallet: `wallets[].label == "stablecoin_yield_strategy"`

### Creating Wallets

```bash
# Create main wallet
just create-wallets
# Or: poetry run python scripts/make_wallets.py -n 1

# Create deterministic wallets from a generated mnemonic (saved to config.json)
poetry run python scripts/make_wallets.py -n 1 --mnemonic

# Create strategy-specific wallet
just create-wallet stablecoin_yield_strategy
# Or: poetry run python scripts/make_wallets.py --label stablecoin_yield_strategy

# Create multiple wallets
poetry run python scripts/make_wallets.py -n 3

# Create keystore files (geth/web3 compatible)
poetry run python scripts/make_wallets.py -n 1 --keystore-password "your-password"
```

## Accessing Configuration in Strategies

Strategies receive configuration automatically through the `config` attribute:

```python
class MyStrategy(Strategy):
    async def deposit(self, **kwargs):
        # Access wallet addresses
        main_wallet = self.config.get("main_wallet", {})
        main_address = main_wallet.get("address")

        strategy_wallet = self.config.get("strategy_wallet", {})
        strategy_address = strategy_wallet.get("address")

        # Access RPC URLs
        rpc_urls = self.config.get("rpc_urls", {})
        base_rpc = rpc_urls.get("8453")

        # Access strategy-specific config
        custom_param = self.config.get("my_custom_param", "default")
```

## Environment-Specific Configuration

For different environments, create separate config files:

```bash
# Development
poetry run python -m wayfinder_paths.run_strategy my_strategy --config config.dev.json

# Production
poetry run python -m wayfinder_paths.run_strategy my_strategy --config config.prod.json
```

## Security Best Practices

1. **Never commit `config.json`** - Add it to `.gitignore`
2. **Use test wallets** - Generated wallets are for testing only
3. **Rotate API keys** - Change keys if compromised
4. **Protect private keys** - Never share or expose them

## Troubleshooting

### "Authentication failed"
- Verify `system.api_key` is set correctly
- Check that the API key has proper permissions
- Ensure the key hasn't expired

### "Wallet not found"
- Run `just create-wallets` to generate wallets
- Check that `config.json` exists in the repository root
- Verify wallet labels match strategy directory names

### "Invalid config"
- Ensure `config.json` is valid JSON
- Check that all required fields are present
- Verify the file structure matches the examples above

### "RPC error"
- Check RPC URL is correct and accessible
- Verify the chain ID matches the RPC endpoint
- Try a different RPC provider if rate limited
