"""Builds the list of symbols to screen: active, tradable US common stocks (no ETFs/funds/etc.)."""
from __future__ import annotations

import re

from alpaca.trading.enums import AssetClass, AssetStatus
from alpaca.trading.requests import GetAssetsRequest


def name_filter(keywords: list[str], patterns: list[str] = ()) -> re.Pattern:
    """Case-insensitive. Keywords match as whole words with an optional plural "s", so "Unit"
    excludes "... Units" but not "United Airlines". Patterns are raw regexes."""
    words = r"\b(?:" + "|".join(re.escape(k) for k in keywords) + r")s?\b"
    return re.compile("|".join([words, *patterns]), re.IGNORECASE)


def is_eligible(asset, exchanges: set[str], excluded_names: re.Pattern) -> bool:
    sym = asset.symbol
    exchange = getattr(asset.exchange, "value", asset.exchange)
    return (
        asset.tradable
        and exchange in exchanges
        and sym.isalpha()                      # drops BRK.B, preferreds like ABC-P, warrants, etc.
        and not excluded_names.search(asset.name or "")
    )


def get_universe(trading_client, cfg: dict) -> list[str]:
    u = cfg["universe"]
    assets = trading_client.get_all_assets(
        GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY)
    )
    exchanges = set(u["exchanges"])
    pattern = name_filter(u["exclude_name_keywords"], u.get("exclude_name_patterns", []))
    return sorted(a.symbol for a in assets if is_eligible(a, exchanges, pattern))
