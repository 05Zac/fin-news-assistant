"""Tests for bot.py search and grounded answers. Run: python3 -m unittest discover -s tests"""
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
import bot  # noqa: E402
import store  # noqa: E402


class BotTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript((ROOT / "schema.sql").read_text())
        store.migrate(self.conn)
        now = datetime.now(timezone.utc).isoformat()
        for i, title in enumerate(["Nvidia slumps as chip selloff deepens", "Gold rises after weak payrolls",
                                   "Microchip prices rise as AI demand outstrips supply"]):
            store.insert_article(self.conn, "investinglive", {
                "title": title, "description": "x", "url": f"https://a.example/{i}", "published_at": now})
        self.conn.row_factory = sqlite3.Row

    def test_news_by_ticker_and_topic(self):
        self.assertEqual([r["title"] for r in bot.find_articles(self.conn, "NVDA")][0],
                         "Nvidia slumps as chip selloff deepens")
        self.assertEqual(len(bot.find_articles(self.conn, "gold")), 1)
        self.assertEqual(len(bot.find_articles(self.conn, "semiconductors")), 2)
        self.assertIn("No news", bot.format_news("zzz", bot.find_articles(self.conn, "zzz")))

    def test_answer_cites_only_used_articles(self):
        fake = lambda msgs: ("- Gold rose on weak jobs data [1]. [9]", {})  # noqa: E731
        out = bot.answer(self.conn, "why did gold move?", chat=fake)
        self.assertIn("**Sources**\n[1] [Gold rises after weak payrolls]", out)
        self.assertNotIn("[9] [", out)

    def test_answer_falls_back_to_articles_when_ai_fails(self):
        out = bot.answer(self.conn, "what about Nvidia?", chat=lambda msgs: (None, {}))
        self.assertIn("didn't answer in time", out)
        self.assertIn("Nvidia slumps", out)


class MonthTest(unittest.TestCase):
    def test_month_range(self):
        import datetime as dt
        today = dt.date(2026, 12, 7)
        self.assertEqual(bot.month_range("gold in October?", today), ("2026-10-01", "2026-11-01"))
        self.assertEqual(bot.month_range("what about dec", today), ("2026-12-01", "2027-01-01"))
        self.assertEqual(bot.month_range("Jan 2026 CPI", today), ("2026-01-01", "2026-02-01"))
        self.assertIsNone(bot.month_range("Fed may hike", today))
        self.assertIsNone(bot.month_range("why is gold up", today))


class AskModesTest(BotTest):
    def test_link_is_fetched_and_summarized(self):
        seen = {}
        def chat(msgs):
            seen["user"] = msgs[1]["content"]
            return "TL;DR: Gold up.", {}
        out = bot.answer(self.conn, "sum this https://news.example/gold-story please", chat=chat,
                         fetch=lambda url: "Gold rose 2% after payrolls missed. " * 10)
        self.assertIn("https://news.example/gold-story", seen["user"])
        self.assertIn("Gold rose 2%", seen["user"])
        self.assertTrue(out.startswith("TL;DR: Gold up.") and "<https://news.example/gold-story>" in out)

    def test_unreadable_link_says_so(self):
        def boom(url):
            raise ValueError("that link isn't a public web page")
        out = bot.answer(self.conn, "http://127.0.0.1:3001/x", chat=lambda m: ("x", {}), fetch=boom)
        self.assertIn("couldn't read that link (that link isn't a public web page)", out)

    def test_empty_is_recap_and_topic_is_summary(self):
        asked = []
        chat = lambda msgs: (asked.append(msgs[1]["content"]) or "TL;DR: ok [1]", {})  # noqa: E731
        bot.answer(self.conn, "", chat=chat)
        bot.answer(self.conn, "NVDA", chat=chat)
        self.assertIn("most important market news", asked[0])
        self.assertIn("Summarize the recent news about NVDA", asked[1])
        self.assertIn("Nvidia slumps", asked[1])

    def test_private_addresses_refused(self):
        for url in ("http://127.0.0.1:3001/", "http://192.168.0.10/", "file:///etc/passwd", "http://localhost/"):
            self.assertFalse(bot._public_url(url), url)


class CaseTest(BotTest):
    def test_lowercase_company_and_ticker_found(self):
        for q in ("how was nvidia doing", "nvda news", "NVDA"):
            self.assertTrue(any("Nvidia" in r["title"] for r in bot.find_articles(self.conn, q)), q)

    def test_leaked_tags_removed(self):
        self.assertEqual(bot._clean("- point [1]</arg_value></tool_call>"), "- point [1]")


class RelativeTest(unittest.TestCase):
    def test_relative_range(self):
        self.assertEqual(bot.relative_range("past 2 weeks"), ("-14 days", "9999-12-31"))
        self.assertEqual(bot.relative_range("over the last month"), ("-31 days", "9999-12-31"))
        self.assertEqual(bot.relative_range("what happened yesterday"), ("-2 days", "9999-12-31"))
        self.assertIsNone(bot.relative_range("why is gold up"))


class CitationTest(unittest.TestCase):
    def test_wrong_citation_repointed_by_numbers(self):
        rows = [{"title": "ECB's Lane: wise to raise rates", "description": "Lane spoke on Tuesday."},
                {"title": "EUR/USD falls to 1.0853", "description": "worst since April 2025"}]
        out = bot.fix_citations("- Euro at 1.0853, worst since April 2025 [1]\n- Lane backs a hike [1]", rows)
        self.assertEqual(out.splitlines()[0], "- Euro at 1.0853, worst since April 2025 [2]")
        self.assertEqual(out.splitlines()[1], "- Lane backs a hike [1]")


class LiveLookupTest(unittest.TestCase):
    def test_untracked_company_found_on_finnhub(self):
        import os
        from unittest import mock
        calls = []
        def get(url, params):
            calls.append(params)
            if url.endswith("/search"):
                hit = params["q"].lower() == "palantir"
                return {"result": [{"symbol": "PLTR", "description": "Palantir Technologies Inc.",
                                    "type": "Common Stock"}] if hit else
                        [{"symbol": "CMG", "description": "Chipotle Mexican Grill", "type": "Common Stock"}]}
            return [{"headline": "Palantir wins Army deal", "url": "https://p.example/1", "datetime": 1764547200}]
        with mock.patch.dict(os.environ, {"FINNHUB_API_KEY": "k"}):
            rows = bot.live_company_news("how was palantir doing", get=get)
            self.assertEqual(rows[0]["title"], "Palantir wins Army deal")
            self.assertEqual(rows[0]["symbols"], "PLTR")
            self.assertEqual(bot.live_company_news("chip", get=get), [])  # 'chip' is not Chipotle

    def test_plain_claim_repointed_by_words(self):
        rows = [{"title": "Gold rises after weak payrolls", "description": "x"},
                {"title": "Lane says raising interest rates at next ECB meeting is wise", "description": ""}]
        out = bot.fix_citations("- ECB's Lane backs raising interest rates next meeting [1]", rows)
        self.assertTrue(out.endswith("[2]"), out)
