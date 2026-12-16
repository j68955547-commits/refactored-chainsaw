"""Read-only Solana JSON-RPC. getTransaction and getAccountInfo only."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from desk.errors import TransportError
from desk.http import post_json


@dataclass(frozen=True)
class TxView:
    found: bool
    err: object
    accounts: frozenset[str]
    token_mints: frozenset[str]
    slot: int | None


class PublicRpc:
    def __init__(self, url: str) -> None:
        host = urlparse(url).hostname
        if not host:
            raise TransportError("rpc url missing host")
        self.url = url
        self._hosts = frozenset({host})

    def get_transaction(self, signature: str) -> TxView:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [
                signature,
                {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"},
            ],
        }
        body = post_json(self.url, payload, allowed_hosts=self._hosts)
        if not isinstance(body, dict):
            raise TransportError("rpc payload was not an object")
        return parse_transaction(body, signature)

    def freeze_authority_set(self, mint: str) -> bool:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getAccountInfo",
            "params": [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        }
        body = post_json(self.url, payload, allowed_hosts=self._hosts)
        if not isinstance(body, dict):
            raise TransportError("rpc payload was not an object")
        return parse_freeze_authority(body)


def parse_transaction(body: dict[str, object], signature: str) -> TxView:
    if body.get("error"):
        raise TransportError("rpc error")
    result = body.get("result")
    if result is None:
        return TxView(False, None, frozenset(), frozenset(), None)
    if not isinstance(result, dict):
        raise TransportError("rpc result was not an object")
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    signatures = transaction.get("signatures") if isinstance(transaction, dict) else None
    if isinstance(signatures, list) and signatures and signature not in signatures:
        raise TransportError("rpc returned a different signature")
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    accounts: set[str] = set()
    message = transaction.get("message") if isinstance(transaction, dict) else None
    keys = message.get("accountKeys") if isinstance(message, dict) else None
    for key in keys or []:
        if isinstance(key, str):
            accounts.add(key)
        elif isinstance(key, dict) and isinstance(key.get("pubkey"), str):
            accounts.add(str(key["pubkey"]))
    loaded = meta.get("loadedAddresses") if isinstance(meta.get("loadedAddresses"), dict) else {}
    for bucket in ("writable", "readonly"):
        for key in loaded.get(bucket) or []:
            if isinstance(key, str):
                accounts.add(key)
    mints: set[str] = set()
    for name in ("preTokenBalances", "postTokenBalances"):
        rows = meta.get(name) or []
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("mint"), str):
                mints.add(str(row["mint"]))
    slot = result.get("slot")
    return TxView(
        found=True,
        err=meta.get("err"),
        accounts=frozenset(accounts),
        token_mints=frozenset(mints),
        slot=int(slot) if isinstance(slot, int) else None,
    )


def parse_freeze_authority(body: dict[str, object]) -> bool:
    """True when the mint can freeze, tax, hook, or permanently delegate accounts.

    Raises TransportError when the account cannot be proven to be a mint.
    """
    if body.get("error"):
        raise TransportError("rpc error")
    result = body.get("result")
    if not isinstance(result, dict):
        raise TransportError("mint account missing")
    value = result.get("value")
    if not isinstance(value, dict):
        raise TransportError("mint account missing")
    data = value.get("data")
    parsed = data.get("parsed") if isinstance(data, dict) else None
    if not isinstance(parsed, dict) or parsed.get("type") != "mint":
        raise TransportError("account is not a mint")
    info = parsed.get("info")
    if not isinstance(info, dict):
        raise TransportError("mint info missing")
    if info.get("freezeAuthority"):
        return True
    extensions = info.get("extensions") or []
    if not isinstance(extensions, list):
        return False
    for extension in extensions:
        if not isinstance(extension, dict):
            continue
        name = extension.get("extension")
        state = extension.get("state") if isinstance(extension.get("state"), dict) else {}
        if name == "permanentDelegate" and state.get("delegate"):
            return True
        if name == "transferHook" and state.get("programId"):
            return True
        if name == "defaultAccountState" and state.get("state") not in (None, "initialized"):
            return True
        if name == "transferFeeConfig":
            fee = _transfer_fee_bps(state)
            if fee is None or fee >= 1000:
                return True
    return False


def _transfer_fee_bps(state: dict[str, object]) -> int | None:
    for key in ("newerTransferFee", "olderTransferFee"):
        fee = state.get(key)
        if isinstance(fee, dict) and "transferFeeBasisPoints" in fee:
            try:
                return int(fee["transferFeeBasisPoints"])
            except (TypeError, ValueError):
                return None
    return None
