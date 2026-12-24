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
DAYS = 7  # default window; FOMO_LOOKBACK_DAYS raises it
ALLOWED_DAYS = (7, 14, 30, 90, 180, 365)  # windows of the API that are long enough for this check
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


async def _daily_mentions(client: httpx.AsyncClient, base: str, days: int) -> Tuple[str, List[Tuple[str, int]]]:
    """Return the coin name and its (date, mentions) points, oldest first."""
    coin = await _get(client, "get_crypto_details", {"identifier": base})
    chart = await _get(
        client,
        "get_chart_data",
        {"class": "crypto", "identifier": coin["symbol"], "kind": "mentions", "days": days},
    )
    points = sorted(
        (p["date"], p["value"])
        for p in chart["series"]
        # NaN and infinity fail this comparison too.
        if p["value"] is not None and 0 <= p["value"] <= MAX_COUNT
    )
    return coin["name"], points


def _refusal(response: httpx.Response) -> Optional[str]:
    """What to tell the trader when the key cannot serve the request, ``None`` for other errors."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    if response.status_code == 401:
        return "the API key was not accepted, check ASSETFEED_API_KEY."
    if code == "tier_restricted":
        return "this key does not include that many days, set FOMO_LOOKBACK_DAYS to 7."
    if code in ("credits_exhausted", "insufficient_credits", "member_limit_reached"):
        return "this key has no requests left for now, try again later or check the key in your AssetFeed account."
    if response.status_code == 429:
        return "too many requests with this key for now, try again later."
    if response.status_code == 403:
        return "this key is not allowed to read this data, check the key in your AssetFeed account."
    return None


def _not_run(trade: Trade, reason: str) -> List[GuardianAlert]:
    return [
        GuardianAlert(
            level=AlertLevel.INFO,
            title="Crowd attention check did not run",
            message=f"AssetFeed: {reason} Your other checks ran as usual.",
            trade=trade,
            source="emotion_detector.crowd_attention",
        )
    ]


async def check_crowd_attention(
    trade: Trade,
    api_key: str,
    multiple: float = 3.0,
    min_mentions: int = 50,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    days: int = DAYS,
) -> List[GuardianAlert]:
    """
    Compare the two newest days of mentions with the average of the earlier days.
    Only long entries are checked, over the last ``days`` days. Without a key, or if AssetFeed
    cannot be reached, no alert is returned. If the key or the window is refused, an info alert
    says why. The other guardian checks carry on in every case.
    """
    if not api_key or trade.side != TradeSide.LONG:
        return []

    if days not in ALLOWED_DAYS:
        return _not_run(trade, "FOMO_LOOKBACK_DAYS must be 7, 14, 30, 90, 180 or 365.")

    base = base_symbol(trade.symbol)
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"}, timeout=5.0, transport=transport
        ) as client:
            name, points = await _daily_mentions(client, base, days)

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
        reason = _refusal(exc.response) if isinstance(exc, httpx.HTTPStatusError) else None
        return _not_run(trade, reason) if reason else []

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
