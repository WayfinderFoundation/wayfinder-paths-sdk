"""Miner-side wire encoders the FLOP tests use to play a miner. The SDK only decodes."""

from typing import Any

from wayfinder_paths.core.flop.miner import TurnReceipt, to_hex
from wayfinder_paths.core.flop.wire import ModelIdentity


def encode_model_identity(identity: ModelIdentity) -> dict[str, Any]:
    return {
        "requestedSlug": identity.requested_slug,
        "registryModel": identity.registry_model,
        "registryVersion": identity.registry_version,
        "modelHash": to_hex(identity.model_hash),
        "precision": identity.precision,
        "decodePolicyHash": to_hex(identity.decode_policy_hash),
        "measuredRoot": to_hex(identity.measured_root),
        "backendModelName": identity.backend_model_name,
    }


def encode_turn_receipt(receipt: TurnReceipt) -> dict[str, Any]:
    wire: dict[str, Any] = {
        "leafVersion": receipt.leaf_version.name,
        "turnIndex": receipt.turn_index,
        "hIn": to_hex(receipt.h_in),
        "hOut": to_hex(receipt.h_out),
        "output": to_hex(receipt.output),
        "gN": str(receipt.g_n),
        "minerRecvMs": str(receipt.miner_recv_ms),
        "minerDoneMs": str(receipt.miner_done_ms),
        "latencyMs": str(receipt.latency_ms),
        "enclaveSig": to_hex(receipt.enclave_sig),
        "runningRoot": to_hex(receipt.running_root),
    }
    if receipt.decode_policy_hash is not None:
        wire["decodePolicyHash"] = to_hex(receipt.decode_policy_hash)
    if receipt.prompt_tokens is not None:
        wire["promptTokens"] = str(receipt.prompt_tokens)
    if receipt.completion_tokens is not None:
        wire["completionTokens"] = str(receipt.completion_tokens)
    if receipt.finish_reason is not None:
        wire["finishReason"] = receipt.finish_reason
    if receipt.model_identity is not None:
        wire["modelIdentity"] = encode_model_identity(receipt.model_identity)
    if receipt.h_ids is not None:
        wire["hIds"] = to_hex(receipt.h_ids)
    if receipt.toploc_commitment_hash is not None:
        wire["toplocCommitmentHash"] = to_hex(receipt.toploc_commitment_hash)
    return wire
