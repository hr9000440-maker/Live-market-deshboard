import unittest

from ai_hacker_precision import assess_paper_candidate, validate_candles


class PrecisionAuditorTests(unittest.TestCase):
    def setUp(self):
        self.now = 10_000_000_000
        self.candles = {}
        for tf, interval in (("1m", 60_000), ("5m", 300_000), ("15m", 900_000)):
            rows = []
            for i in range(30):
                close = 100 + i
                rows.append({
                    "start_time": self.now - interval * (30 - i),
                    "open": close - 0.2,
                    "high": close + 0.5,
                    "low": close - 0.5,
                    "close": close,
                    "volume": 100,
                    "closed": True,
                })
            self.candles[tf] = rows

    def test_stale_data_is_rejected(self):
        rows = [dict(row) for row in self.candles["1m"]]
        for row in rows:
            row["start_time"] -= 10 * 60_000
        ok, errors, _ = validate_candles(rows, "1m", self.now)
        self.assertFalse(ok)
        self.assertTrue(any("stale" in error for error in errors))

    def test_duplicate_candles_are_rejected(self):
        rows = [dict(row) for row in self.candles["5m"]]
        rows[-1]["start_time"] = rows[-2]["start_time"]
        ok, errors, _ = validate_candles(rows, "5m", self.now)
        self.assertFalse(ok)
        self.assertTrue(any("duplicate" in error for error in errors))

    def test_missing_option_or_fundamental_evidence_never_qualifies(self):
        result = assess_paper_candidate(self.candles, now_ms=self.now)
        self.assertEqual(result["mode"], "PAPER_ONLY")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["status"], "PAPER_WAIT")

    def test_complete_evidence_is_paper_candidate_only(self):
        option_chain = {
            "confirmed": True, "timestamp_ms": self.now - 1_000,
            "spread_pct": 1.0, "bid": 1.0, "ask": 1.01,
            "volume": 100, "open_interest": 500,
        }
        fundamentals = {
            "reviewed": True, "timestamp_ms": self.now - 60_000,
            "source_count": 2, "risk_level": "NORMAL",
        }
        result = assess_paper_candidate(
            self.candles, option_chain, fundamentals, now_ms=self.now
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["status"], "PAPER_STRONG_CANDIDATE")
        self.assertEqual(result["mode"], "PAPER_ONLY")


    def test_option_chain_rejects_wide_spread(self):
        from ai_hacker_precision import validate_option_chain
        chain = {
            "confirmed": True, "timestamp_ms": self.now - 1000,
            "contracts": [{
                "symbol": "BTC-CALL", "side": "CALL", "strike": 60000,
                "bid": 100, "ask": 110, "volume": 10, "open_interest": 100,
            }],
        }
        ok, errors, accepted = validate_option_chain(chain, self.now, max_spread_pct=2)
        self.assertFalse(ok)
        self.assertEqual(accepted, [])
        self.assertTrue(any("spread exceeds" in error for error in errors))

    def test_paper_signal_uses_conservative_same_candle_rule(self):
        from ai_hacker_precision import audit_paper_signal
        result = audit_paper_signal(
            {"side": "CALL", "entry": 100, "stop": 75, "target": 125},
            [{"high": 130, "low": 70}],
        )
        self.assertEqual(result["status"], "STOP_FIRST_UNKNOWN")
        self.assertTrue(result["paper_only"])

    def test_learning_report_never_changes_live_strategy(self):
        from ai_hacker_precision import summarize_paper_learning
        report = summarize_paper_learning([
            {"status": "TARGET_HIT", "gross_return_pct": 25},
            {"status": "STOP_HIT", "gross_return_pct": -25},
            {"status": "PENDING"},
        ])
        self.assertEqual(report["target_hit_rate_pct"], 50)
        self.assertFalse(report["live_strategy_changed"])


class DataBridgeTests(unittest.TestCase):
    def test_live_option_proxy_timestamp_is_not_fabricated(self):
        from ai_hacker_data_bridge import normalize_option_chain
        payload = {
            "updated_at": "2026-11-29T03:00:00+00:00",
            "rows": [{"instrument_name": "BTC-C", "bid_price": 1, "ask_price": 1.01,
                      "strike": 60000, "volume": 10, "open_interest": 20}],
        }
        self.assertIsNone(normalize_option_chain(payload))

    def test_bridge_fails_closed_without_fundamental_provider(self):
        from ai_hacker_data_bridge import audit_coin
        now = 10_000_000_000

        def fake_fetch(url, timeout=10):
            interval = int(url.split("interval=")[1].split("&")[0])
            step = interval * 60_000
            rows = []
            for i in reversed(range(30)):
                start = now - step * (30 - i)
                close = 100 + i
                rows.append([str(start), str(close - 0.2), str(close + 0.5),
                             str(close - 0.5), str(close), "100", str(start + step - 1), "1"])
            return {"retCode": 0, "result": {"list": rows}}

        result = audit_coin(fake_fetch, "BTC", now_ms=now)
        self.assertEqual(result["mode"], "PAPER_ONLY")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["fundamental_status"], "NOT_CONNECTED")
        self.assertEqual(result["option_chain_status"], "UPSTREAM_TIMESTAMP_MISSING")


class FundamentalNewsTests(unittest.TestCase):
    def test_two_independent_recent_news_sources_are_required(self):
        from email.utils import formatdate
        from ai_hacker_news import analyze_news, FEEDS
        now = 10_000_000_000
        pub_date = formatdate(now / 1000 - 60, usegmt=True)
        xml = (
            "<rss><channel><item><title>Bitcoin ETF inflows continue</title>"
            "<description>Bitcoin adoption expands</description><pubDate>"
            + pub_date + "</pubDate></item></channel></rss>"
        ).encode()

        def one_source(url):
            if "coindesk" in url:
                return xml
            return b"<rss><channel></channel></rss>"

        evidence, report = analyze_news("BTC", fetch_bytes=one_source, now_ms=now)
        self.assertIsNone(evidence)
        self.assertEqual(report["status"], "INSUFFICIENT_INDEPENDENT_NEWS")

    def test_two_sources_with_high_risk_news_are_flagged(self):
        from email.utils import formatdate
        from ai_hacker_news import analyze_news
        now = 10_000_000_000
        pub_date = formatdate(now / 1000 - 60, usegmt=True)
        xml = (
            "<rss><channel><item><title>Bitcoin exchange hack exploit report</title>"
            "<description>Bitcoin security incident</description><pubDate>"
            + pub_date + "</pubDate></item></channel></rss>"
        ).encode()

        evidence, report = analyze_news("BTC", fetch_bytes=lambda url: xml, now_ms=now)
        self.assertEqual(evidence["source_count"], 2)
        self.assertEqual(evidence["risk_level"], "HIGH")
        self.assertEqual(report["risk_level"], "HIGH")


if __name__ == "__main__":
    unittest.main()
