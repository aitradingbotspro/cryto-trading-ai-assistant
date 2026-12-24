"""
Crowd attention check: warn when a long is opened on a coin that just jumped in mentions.

Uses daily mention counts from AssetFeed (https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=cryto-trading-ai-assistant).
The newest day in the data can be a couple of days old, so the check works with
whatever dates arrive and names the date in the alert.
"""
import logging
import re
from typing import List, Optional, Tuple

import httpx

from app.models import AlertLevel, GuardianAlert, Trade, TradeSide

logger = logging.getLogger(__name__)

API_URL = "https://api.assetfeed.com/api/v2"
DAYS = 7
RECENT_DAYS = 2  # a jump on either of the two newest days counts
MIN_EARLIER_DAYS = 3
MAX_COUNT = 1e12  # anything above, below zero or not a number is not a count


def base_symbol(symbol: str) -> str:
    """Turn an exchange pair such as BINANCE:1000PEPEUSDT.P into PEPE."""
    pair = symbol.upper().split(":")[-1]
    pair = re.sub(r"\.P$", "", pair)
    pair = re.sub(r"[-_/]", "", pair)
    pair = re.sub(r"(?<=.)(USDT|USDC|BUSD|FDUSD|USD|PERP)$", "", pair)
    return re.sub(r"^(1000000|10000|1000)(?=[A-Z])", "", pair)


async def _get(client: httpx.AsyncClient, name: str, params: dict) -> dict:
    response = await client.get(f"{API_URL}/{name}", params=params)
    response.raise_for_status()
    body = response.json()
    if not body["success"]:
        raise ValueError("request was not successful")
    return body["data"]


async def _daily_mentions(client: httpx.AsyncClient, base: str) -> Tuple[str, List[Tuple[str, int]]]:
    """Return the coin name and its (date, mentions) points, oldest first."""
    coin = await _get(client, "get_crypto_details", {"identifier": base})
    chart = await _get(
        client,
        "get_chart_data",
        {"class": "crypto", "identifier": coin["symbol"], "kind": "mentions", "days": DAYS},
    )
    points = sorted(
        (p["date"], p["value"])
        for p in chart["series"]
        # NaN and infinity fail this comparison too.
        if p["value"] is not None and 0 <= p["value"] <= MAX_COUNT
    )
    return coin["name"], points


async def check_crowd_attention(
    trade: Trade,
    api_key: str,
    multiple: float = 3.0,
    min_mentions: int = 50,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> List[GuardianAlert]:
    """
    Compare the two newest days of mentions with the average of the earlier days.
    Only long entries are checked. Without a key, or if AssetFeed cannot be read,
    no alert is returned and the other guardian checks carry on.
    """
    if not api_key or trade.side != TradeSide.LONG:
        return []

    base = base_symbol(trade.symbol)
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"}, timeout=5.0, transport=transport
        ) as client:
            name, points = await _daily_mentions(client, base)

        earlier, recent = points[:-RECENT_DAYS], points[-RECENT_DAYS:]
        if len(earlier) < MIN_EARLIER_DAYS:
            return []
        date, peak = max(recent, key=lambda p: p[1])
        average = sum(value for _, value in earlier) / len(earlier)
        if peak < min_mentions or peak < average * multiple:
            return []
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        # Log the kind of failure only, never the request headers.
        logger.warning("Crowd attention check skipped for %s: %s", base, type(exc).__name__)
        return []

    compared = (
        f"{peak / average:.1f}x its average of {average:.0f}"
        if average
        else "with none"
    )
    return [
        GuardianAlert(
            level=AlertLevel.WARNING,
            title="Long on a coin with a mention spike",
            message=(
                f"{name} ({base}) had {peak} mentions on {date} (UTC), {compared} "
                f"over the {len(earlier)} earlier days. Check that this is your setup and not FOMO. "
                "Mentions do not show where the price will go. Data: AssetFeed."
            ),
            trade=trade,
            source="emotion_detector.crowd_attention",
        )
    ]
