"""
Tests for the crowd attention (FOMO) check. AssetFeed responses are mocked.

Run with: python -m unittest discover -s tests
"""
import json
import socketserver
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx

from app.config import Settings
from app.guardian import run_guardian_checks
from app.models import ExchangeName, RiskRule, Trade, TradeSide
from modules.emotion_detector.crowd_attention import base_symbol, check_crowd_attention

# Seven days, oldest first. The series ends the day before yesterday.
QUIET = [100, 90, 110, 100, 100, 105, 95]
JUMP = [100, 90, 110, 100, 100, 105, 420]


def series(values):
    last = datetime.now(timezone.utc).date() - timedelta(days=2)
    first = last - timedelta(days=len(values) - 1)
    return [{"date": (first + timedelta(days=i)).isoformat(), "value": v} for i, v in enumerate(values)]


class FakeApi:
    def __init__(self, values=JUMP, status=200, chart_body=None, error=None):
        self.values = values
        self.status = status
        self.chart_body = chart_body
        self.error = error
        self.requests = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        if self.status != 200:
            return httpx.Response(self.status, json={"success": False, "error": {"code": "nope"}})
        if request.url.path.endswith("/get_crypto_details"):
            data = {"id": 1, "symbol": "BTC", "name": "Bitcoin", "type": "coin"}
            return httpx.Response(200, json={"success": True, "data": data})
        body = self.chart_body
        if body is None:
            body = {"success": True, "data": {"kind": "mentions", "series": series(self.values)}}
        return httpx.Response(200, json=body)


def trade(side=TradeSide.LONG, symbol="BTCUSDT"):
    return Trade(exchange=ExchangeName.BINANCE, symbol=symbol, side=side, size=0.01, entry_price=65000)


class CrowdAttentionTest(unittest.IsolatedAsyncioTestCase):
    async def check(self, api, current=None, api_key="test-key", **kwargs):
        return await check_crowd_attention(current or trade(), api_key, transport=api.transport, **kwargs)

    async def test_warns_when_latest_day_jumps(self):
        api = FakeApi()
        alerts = await self.check(api)

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].level.value, "warning")
        self.assertEqual(alerts[0].source, "emotion_detector.crowd_attention")
        self.assertEqual(alerts[0].trade.symbol, "BTCUSDT")
        latest = series(JUMP)[-1]["date"]
        self.assertIn(f"420 mentions on {latest} (UTC)", alerts[0].message)
        self.assertIn("4.2x", alerts[0].message)

    async def test_requests_seven_days_for_the_coin_symbol(self):
        api = FakeApi()
        await self.check(api)

        details, chart = api.requests
        self.assertEqual(details.url.path, "/api/v2/get_crypto_details")
        self.assertEqual(dict(details.url.params), {"identifier": "BTC"})
        self.assertEqual(chart.url.path, "/api/v2/get_chart_data")
        self.assertEqual(
            dict(chart.url.params),
            {"class": "crypto", "identifier": "BTC", "kind": "mentions", "days": "7"},
        )
        for request in api.requests:
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")

    async def test_warns_when_the_day_before_the_latest_jumped(self):
        alerts = await self.check(FakeApi([100, 90, 110, 100, 100, 420, 130]))

        self.assertEqual(len(alerts), 1)
        self.assertIn(series(QUIET)[-2]["date"], alerts[0].message)

    async def test_quiet_week_gives_no_alert(self):
        self.assertEqual(await self.check(FakeApi(QUIET)), [])

    async def test_tiny_counts_give_no_alert(self):
        self.assertEqual(await self.check(FakeApi([2, 2, 2, 2, 2, 2, 20])), [])

    async def test_silent_week_then_many_mentions(self):
        alerts = await self.check(FakeApi([0, 0, 0, 0, 0, 0, 80]))

        self.assertEqual(len(alerts), 1)
        self.assertNotIn("x its average", alerts[0].message)

    async def test_thresholds_are_adjustable(self):
        api = FakeApi([10, 10, 10, 10, 10, 10, 25])

        self.assertEqual(await self.check(api), [])
        self.assertEqual(len(await self.check(api, multiple=2.0, min_mentions=20)), 1)

    async def test_too_few_days_gives_no_alert(self):
        self.assertEqual(await self.check(FakeApi([10, 10, 10, 500])), [])

    async def test_shorts_and_missing_key_make_no_requests(self):
        api = FakeApi()

        self.assertEqual(await self.check(api, trade(side=TradeSide.SHORT)), [])
        self.assertEqual(await self.check(api, api_key=""), [])
        self.assertEqual(api.requests, [])

    async def test_api_problems_are_logged_and_skipped(self):
        broken = [
            FakeApi(status=401),
            FakeApi(status=429),
            FakeApi(status=500),
            FakeApi(error=httpx.ConnectTimeout("timed out")),
            FakeApi(chart_body={"success": False, "data": None}),
            FakeApi(chart_body={"success": True, "data": {"series": None}}),
            FakeApi(chart_body={"success": True, "data": {"series": [{"date": "x"}]}}),
        ]
        for api in broken:
            with self.assertLogs("modules.emotion_detector.crowd_attention", "WARNING") as logs:
                self.assertEqual(await self.check(api), [])
            self.assertNotIn("test-key", "".join(logs.output))

    def test_base_symbol(self):
        cases = {
            "BTCUSDT": "BTC",
            "btc/usdt": "BTC",
            "ETH-USDC": "ETH",
            "BINANCE:BTCUSDT.P": "BTC",
            "SOLPERP": "SOL",
            "1000PEPEUSDT": "PEPE",
            "BTC": "BTC",
        }
        for symbol, expected in cases.items():
            self.assertEqual(base_symbol(symbol), expected, symbol)


class UnusableNumbersTest(unittest.IsolatedAsyncioTestCase):
    """Numbers that JSON parsing lets through but that are not real counts."""

    BAD = ("1e999", "Infinity", "-Infinity", "NaN", "1" + "0" * 400, "-5")

    async def check(self, text, position):
        values = list(JUMP)
        values[position] = "BAD"
        body = {"success": True, "data": {"kind": "mentions", "series": series(values)}}
        raw = json.dumps(body).replace('"BAD"', text).encode()

        def handle(request):
            if request.url.path.endswith("/get_crypto_details"):
                return httpx.Response(200, json={"success": True, "data": {"symbol": "BTC", "name": "Bitcoin"}})
            return httpx.Response(200, content=raw, headers={"Content-Type": "application/json"})

        return await check_crowd_attention(trade(), "test-key", transport=httpx.MockTransport(handle))

    async def test_unusable_latest_day_is_treated_as_missing(self):
        for text in self.BAD:
            with self.subTest(value=text[:12]):
                self.assertEqual(await self.check(text, 6), [])

    async def test_unusable_earlier_day_is_left_out_of_the_average(self):
        for text in self.BAD:
            with self.subTest(value=text[:12]):
                alerts = await self.check(text, 0)

                self.assertEqual(len(alerts), 1)
                self.assertIn("420 mentions", alerts[0].message)
                self.assertIn("over the 4 earlier days", alerts[0].message)


class CutConnectionTest(unittest.IsolatedAsyncioTestCase):
    """A real local server that closes the connection halfway through the body."""

    async def test_cut_body_is_logged_and_skipped(self):
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(4096)
                self.request.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"success": true,')

        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        with mock.patch("modules.emotion_detector.crowd_attention.API_URL", base), self.assertLogs(
            "modules.emotion_detector.crowd_attention", "WARNING"
        ) as logs:
            alerts = await check_crowd_attention(trade(), "test-key", transport=httpx.AsyncHTTPTransport())

        self.assertEqual(alerts, [])
        self.assertIn("RemoteProtocolError", logs.output[0])


class GuardianPipelineTest(unittest.IsolatedAsyncioTestCase):
    async def run_checks(self, api_key):
        api = FakeApi()
        settings = Settings(_env_file=None, assetfeed_api_key=api_key)
        real_client = httpx.AsyncClient

        def client(**kwargs):
            kwargs["transport"] = api.transport
            return real_client(**kwargs)

        with mock.patch("app.guardian.get_settings", return_value=settings), mock.patch.object(
            httpx, "AsyncClient", client
        ):
            alerts = await run_guardian_checks(trade(), None, RiskRule(), recent_trades=[])
        return api, [a.source for a in alerts]

    async def test_alert_joins_the_other_checks(self):
        _, sources = await self.run_checks("test-key")

        self.assertIn("emotion_detector.crowd_attention", sources)

    async def test_without_a_key_nothing_changes(self):
        api, sources = await self.run_checks("")

        self.assertNotIn("emotion_detector.crowd_attention", sources)
        self.assertEqual(api.requests, [])


if __name__ == "__main__":
    unittest.main()
