# pyright: strict
"""Optional daily mentions and sentiment from AssetFeed, for the markets it can name.

The block is added only when ASSETFEED_API_KEY is set. A failed request never stops a cycle,
and only dates and numbers are taken from a reply, so no third party text reaches a prompt.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from datetime import date, datetime
from typing import cast
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fund.clock import utc_day
from fund.contracts import Attention, CycleRecord, DailyReading, MarketAttention, MarketSpec

logger = logging.getLogger(__name__)

_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
_DAYS = 7
_TIMEOUT_SECONDS = 10.0
# A missing asset or series. Other failures (key, rate limit, outage) end the fetch.
_SKIPPABLE = (404, 422)

ASSETS: dict[str, tuple[str, str]] = {
    "xyz:NVDA": ("stock", "NVDA"),
    "xyz:AAPL": ("stock", "AAPL"),
    "xyz:MSFT": ("stock", "MSFT"),
    "xyz:TSLA": ("stock", "TSLA"),
    "xyz:GOLD": ("commodity", "gold"),
    "BTC": ("crypto", "bitcoin"),
    "ETH": ("crypto", "ethereum"),
}


def attention_for_cycle(
    api_key: str, universe: list[MarketSpec], now: datetime, earlier: Sequence[CycleRecord]
) -> Attention | None:
    """Reuse the readings already fetched on this UTC day, otherwise fetch them.

    The values are daily, so later cycles of the same day need no new requests.
    """
    for record in reversed(earlier):
        stored = record.snapshot.attention
        if stored is not None and utc_day(stored.fetched_at) == utc_day(now):
            return stored
    return fetch_attention(api_key, universe, now)


def fetch_attention(api_key: str, universe: list[MarketSpec], now: datetime) -> Attention | None:
    """Fetch seven days of mentions and sentiment. Return None when nothing arrived."""
    markets: list[MarketAttention] = []
    for spec in universe:
        asset = ASSETS.get(spec.symbol)
        if asset is None:
            continue
        series: dict[str, list[DailyReading]] = {"mentions": [], "index": []}
        stopped = False
        for kind in series:
            try:
                series[kind] = _series(api_key, asset, kind)
            except HTTPError as exc:
                logger.warning("AssetFeed %s %s failed with HTTP %s.", spec.symbol, kind, exc.code)
                stopped = exc.code not in _SKIPPABLE
            except (OSError, ValueError) as exc:
                logger.warning("AssetFeed %s %s failed: %s", spec.symbol, kind, type(exc).__name__)
                # An unreadable reply affects one series. A network failure would repeat for all.
                stopped = isinstance(exc, OSError)
            if stopped:
                break
        if series["mentions"] or series["index"]:
            markets.append(
                MarketAttention(symbol=spec.symbol, mentions=series["mentions"], sentiment=series["index"])
            )
        if stopped:
            break
    return Attention(fetched_at=now, markets=markets) if markets else None


def _series(api_key: str, asset: tuple[str, str], kind: str) -> list[DailyReading]:
    asset_class, identifier = asset
    query = urlencode({"class": asset_class, "identifier": identifier, "kind": kind, "days": _DAYS})
    request = Request(f"{_URL}?{query}", headers={"User-Agent": "ai-hedge-fund"})
    # Unredirected, so the key is never forwarded to another host.
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    with urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
        payload: object = json.load(response)
    rows = _field(_field(payload, "data"), "series")
    if not isinstance(rows, list):
        raise ValueError("no series in reply")
    readings = [_reading(row) for row in cast(list[object], rows)]
    return sorted(readings, key=lambda reading: reading.day)[-_DAYS:]


def _field(value: object, name: str) -> object:
    if not isinstance(value, dict):
        raise ValueError("unexpected reply shape")
    return cast(dict[str, object], value).get(name)


def _reading(row: object) -> DailyReading:
    day = _field(row, "date")
    value = _field(row, "value")
    if not isinstance(day, str):
        raise ValueError("date is not a string")
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ValueError("value is not a number")
        value = float(value)
    return DailyReading(day=date.fromisoformat(day), value=value)
