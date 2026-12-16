"""Settings file. Defaults are the safe ones; the loader refuses inconsistent caps."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from desk.base58 import is_pubkey
from desk.decimals import D, q9
from desk.errors import ConfigError

WSOL_MINT = "So11111111111111111111111111111111111111112"
NATIVE_SOL_MINT = "11111111111111111111111111111111"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"

_KEYS = {
    "QUOTE_ASSET_MINT",
    "POOL_ALLOWLIST",
    "WATCHLIST_MINTS",
    "MIN_POOL_AGE",
    "MIN_QUOTE_DEPTH",
    "MAX_SPREAD",
    "MAX_QUOTE_AGE",
    "MAX_PRICE_IMPACT",
    "MAX_SLIPPAGE_BPS",
    "MAX_ORDER_DEBIT",
    "MAX_TOKEN_EXPOSURE",
    "DAILY_LOSS_LIMIT",
    "MAX_OPEN_PLANS",
    "REPORT_CHANNEL",
    "APPROVAL_TTL_SECONDS",
    "SOLANA_RPC_URL",
    "TICKER_PINS",
}


def _as_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    return value


def _pubkeys(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{name} must be a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not is_pubkey(item):
            raise ConfigError(f"{name} has an entry that is not a public address")
        out.append(item)
    return tuple(out)


def _check_rpc(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ConfigError("SOLANA_RPC_URL must be https")
    if parsed.username or parsed.password:
        raise ConfigError("SOLANA_RPC_URL must not carry credentials")
    if parsed.query or parsed.fragment:
        raise ConfigError("SOLANA_RPC_URL must not carry a query or an API key")
    return url


@dataclass(frozen=True)
class Settings:
    QUOTE_ASSET_MINT: str = WSOL_MINT
    POOL_ALLOWLIST: tuple[str, ...] = ()
    WATCHLIST_MINTS: tuple[str, ...] = ()
    MIN_POOL_AGE: int = 3600
    MIN_QUOTE_DEPTH: object = None
    MAX_SPREAD: object = None
    MAX_QUOTE_AGE: int = 20
    MAX_PRICE_IMPACT: object = None
    MAX_SLIPPAGE_BPS: int = 100
    MAX_ORDER_DEBIT: object = None
    MAX_TOKEN_EXPOSURE: object = None
    DAILY_LOSS_LIMIT: object = None
    MAX_OPEN_PLANS: int = 2
    REPORT_CHANNEL: str = "stdout"
    APPROVAL_TTL_SECONDS: int = 180
    SOLANA_RPC_URL: str = DEFAULT_RPC
    TICKER_PINS: tuple[tuple[str, str], ...] = ()
    fixture_mode: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "MIN_QUOTE_DEPTH", q9(D(self.MIN_QUOTE_DEPTH or "10", name="MIN_QUOTE_DEPTH")))
        object.__setattr__(self, "MAX_SPREAD", D(self.MAX_SPREAD or "0.05", name="MAX_SPREAD"))
        object.__setattr__(self, "MAX_PRICE_IMPACT", D(self.MAX_PRICE_IMPACT or "0.02", name="MAX_PRICE_IMPACT"))
        object.__setattr__(self, "MAX_ORDER_DEBIT", q9(D(self.MAX_ORDER_DEBIT or "0.03", name="MAX_ORDER_DEBIT")))
        object.__setattr__(
            self,
            "MAX_TOKEN_EXPOSURE",
            q9(D(self.MAX_TOKEN_EXPOSURE or "0.03", name="MAX_TOKEN_EXPOSURE")),
        )
        object.__setattr__(
            self,
            "DAILY_LOSS_LIMIT",
            q9(D(self.DAILY_LOSS_LIMIT or "0.09", name="DAILY_LOSS_LIMIT")),
        )
        self._validate()

    def _validate(self) -> None:
        if not is_pubkey(self.QUOTE_ASSET_MINT):
            raise ConfigError("QUOTE_ASSET_MINT is not a public address")
        if self.MIN_POOL_AGE < 0:
            raise ConfigError("MIN_POOL_AGE cannot be negative")
        if self.MIN_QUOTE_DEPTH <= 0:
            raise ConfigError("MIN_QUOTE_DEPTH must be positive")
        if not (0 < self.MAX_SPREAD < 1):
            raise ConfigError("MAX_SPREAD must be a fraction between 0 and 1")
        if self.MAX_QUOTE_AGE < 1:
            raise ConfigError("MAX_QUOTE_AGE must be at least 1 second")
        if not (0 < self.MAX_PRICE_IMPACT < 1):
            raise ConfigError("MAX_PRICE_IMPACT must be a fraction between 0 and 1")
        if not 1 <= self.MAX_SLIPPAGE_BPS <= 500:
            raise ConfigError("MAX_SLIPPAGE_BPS must be from 1 to 500")
        if self.MAX_ORDER_DEBIT <= 0:
            raise ConfigError("MAX_ORDER_DEBIT must be positive")
        if self.MAX_ORDER_DEBIT > self.MAX_TOKEN_EXPOSURE:
            raise ConfigError("MAX_ORDER_DEBIT cannot exceed MAX_TOKEN_EXPOSURE")
        if self.MAX_ORDER_DEBIT > self.DAILY_LOSS_LIMIT:
            raise ConfigError("MAX_ORDER_DEBIT cannot exceed DAILY_LOSS_LIMIT")
        if self.MAX_OPEN_PLANS < 1:
            raise ConfigError("MAX_OPEN_PLANS must be at least 1")
        if self.REPORT_CHANNEL != "stdout":
            raise ConfigError("REPORT_CHANNEL only supports stdout")
        if self.APPROVAL_TTL_SECONDS < self.MAX_QUOTE_AGE:
            raise ConfigError("APPROVAL_TTL_SECONDS cannot be shorter than MAX_QUOTE_AGE")
        _check_rpc(self.SOLANA_RPC_URL)
        for ticker, mint in self.TICKER_PINS:
            if not ticker or ticker != ticker.upper():
                raise ConfigError("TICKER_PINS keys must be upper-case tickers")
            if not is_pubkey(mint):
                raise ConfigError(f"TICKER_PINS[{ticker}] is not a public address")
        for mint in self.POOL_ALLOWLIST + self.WATCHLIST_MINTS:
            if not is_pubkey(mint):
                raise ConfigError("allowlist or watchlist entry is not a public address")

    def pin_map(self) -> dict[str, str]:
        return {ticker: mint for ticker, mint in self.TICKER_PINS}

    def accepted_quote_mints(self) -> frozenset[str]:
        mints = {self.QUOTE_ASSET_MINT}
        if self.QUOTE_ASSET_MINT == WSOL_MINT:
            mints.add(NATIVE_SOL_MINT)
        return frozenset(mints)

    def pool_allowed(self, pool: str) -> bool:
        return bool(self.POOL_ALLOWLIST) and pool in self.POOL_ALLOWLIST


def load_settings(path: Path | None = None) -> Settings:
    chosen = path or Path(os.environ.get("DESK_CONFIG", "config/desk.toml"))
    if not chosen.exists():
        return Settings()
    with chosen.open("rb") as handle:
        raw = tomllib.load(handle)
    unknown = set(raw) - _KEYS
    if unknown:
        raise ConfigError("unknown settings: " + ", ".join(sorted(unknown)))
    pins_raw = raw.get("TICKER_PINS", {})
    if not isinstance(pins_raw, dict):
        raise ConfigError("TICKER_PINS must be a table")
    pins: list[tuple[str, str]] = []
    for ticker, mint in pins_raw.items():
        if not isinstance(ticker, str) or not isinstance(mint, str):
            raise ConfigError("TICKER_PINS entries must be strings")
        pins.append((ticker.upper(), mint))
    return Settings(
        QUOTE_ASSET_MINT=str(raw.get("QUOTE_ASSET_MINT", WSOL_MINT)),
        POOL_ALLOWLIST=_pubkeys(raw.get("POOL_ALLOWLIST", []), "POOL_ALLOWLIST"),
        WATCHLIST_MINTS=_pubkeys(raw.get("WATCHLIST_MINTS", []), "WATCHLIST_MINTS"),
        MIN_POOL_AGE=_as_int(raw.get("MIN_POOL_AGE", 3600), "MIN_POOL_AGE"),
        MIN_QUOTE_DEPTH=raw.get("MIN_QUOTE_DEPTH", "10"),
        MAX_SPREAD=raw.get("MAX_SPREAD", "0.05"),
        MAX_QUOTE_AGE=_as_int(raw.get("MAX_QUOTE_AGE", 20), "MAX_QUOTE_AGE"),
        MAX_PRICE_IMPACT=raw.get("MAX_PRICE_IMPACT", "0.02"),
        MAX_SLIPPAGE_BPS=_as_int(raw.get("MAX_SLIPPAGE_BPS", 100), "MAX_SLIPPAGE_BPS"),
        MAX_ORDER_DEBIT=raw.get("MAX_ORDER_DEBIT", "0.03"),
        MAX_TOKEN_EXPOSURE=raw.get("MAX_TOKEN_EXPOSURE", "0.03"),
        DAILY_LOSS_LIMIT=raw.get("DAILY_LOSS_LIMIT", "0.09"),
        MAX_OPEN_PLANS=_as_int(raw.get("MAX_OPEN_PLANS", 2), "MAX_OPEN_PLANS"),
        REPORT_CHANNEL=str(raw.get("REPORT_CHANNEL", "stdout")),
        APPROVAL_TTL_SECONDS=_as_int(raw.get("APPROVAL_TTL_SECONDS", 180), "APPROVAL_TTL_SECONDS"),
        SOLANA_RPC_URL=str(raw.get("SOLANA_RPC_URL", DEFAULT_RPC)),
        TICKER_PINS=tuple(pins),
    )
