import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
import sources  # noqa: E402


class Resp:
    def __init__(self, code, data=None):
        self.status_code, self._data = code, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._data


class SourcesTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript((ROOT / "schema.sql").read_text())

    def test_gdelt_retries_429_then_normalises(self):
        art = {"url": "https://x.example/a", "title": "Abbott Laboratories ( ABT ) shares rise 2 . 5 % , analysts say",
               "seendate": "20261126T224500Z", "domain": "x.example"}
        replies = iter([Resp(429), Resp(429), Resp(200, {"articles": [art]})])
        with mock.patch.object(sources.requests, "get", lambda *a, **k: next(replies)):
            out = sources.fetch_gdelt(sleep=lambda s: None)
        self.assertEqual(out[0]["title"], "Abbott Laboratories (ABT) shares rise 2.5%, analysts say")
        self.assertEqual(out[0]["published_at"], "2026-11-26T22:45:00+00:00")

    def test_failure_cools_off_that_source_only(self):
        now = datetime(2026, 11, 27, 1, 0, tzinfo=timezone.utc)
        calls = []

        def boom(limit):
            calls.append(1)
            raise sources.RateLimited("429")

        with mock.patch.dict(sources.FETCHERS, {"gdelt": lambda limit, conn: boom(limit), "fed": lambda limit, conn: [{"title": "ok"}]}):
            self.assertIsNone(sources.fetch_with_cooloff(self.conn, "gdelt", 10, now))
            self.assertIsNone(sources.fetch_with_cooloff(self.conn, "gdelt", 10, now))  # cooling off: not called
            self.assertEqual(len(calls), 1)
            self.assertEqual(sources.fetch_with_cooloff(self.conn, "fed", 10, now), [{"title": "ok"}])
            later = datetime(2026, 11, 27, 3, 1, tzinfo=timezone.utc)
            self.assertIsNone(sources.fetch_with_cooloff(self.conn, "gdelt", 10, later))  # retried after 2h
            self.assertEqual(len(calls), 2)

    def test_sec_titles_and_window(self):
        self.conn.execute("CREATE TABLE entities (code TEXT, kind TEXT, name TEXT, active INTEGER)")
        self.conn.execute("INSERT INTO entities VALUES ('AAPL','stock','Apple',1)")
        today = datetime.now(timezone.utc).date().isoformat()
        reply = ('noise\n{"ok":true,"data":[{"type":"8-K","filing":"https://sec.example/1",'
                 '"description":"Current report, items 2.02 and 9.01","filed":"%s"},'
                 '{"type":"8-K","filing":"https://sec.example/old","description":"items 5.02","filed":"2020-01-01"}]}' % today)
        out = sources.fetch_sec(conn=self.conn, run=lambda args: reply)
        self.assertEqual([a["title"] for a in out], ["Apple (AAPL) 8-K: results (earnings)"])

    def test_sec_foreign_issuer_falls_back_to_6k(self):
        self.conn.execute("CREATE TABLE entities (code TEXT, kind TEXT, name TEXT, active INTEGER)")
        self.conn.execute("INSERT INTO entities VALUES ('TSM','stock','TSMC',1)")
        today = datetime.now(timezone.utc).date().isoformat()
        def run(args):
            if "formType=8-K" in args:
                return '{"ok":false,"class":"input","reason":"no results for these args"}'
            return '{"ok":true,"data":[{"type":"6-K","filing":"https://sec.example/6k","description":"x","filed":"%s"}]}' % today
        out = sources.fetch_sec(conn=self.conn, run=run)
        self.assertEqual([a["title"] for a in out], ["TSMC (TSM) 6-K: foreign issuer report"])

    def test_title_only_releases_get_a_description(self):
        self.assertEqual(sources.describe("ecb", "https://www.ecb.europa.eu/press/accounts/2026/html/x.html",
                                          title="Meeting of 28-29 October 2026"),
                         "European Central Bank (ECB) account (minutes) of a monetary policy meeting.")
        self.assertEqual(sources.describe("fed", "https://f.example/monetary20261124a.htm", "Monetary Policy",
                                          "Minutes of the board", "Minutes of the board"),
                         "Federal Reserve monetary policy.")
        self.assertEqual(sources.describe("gdelt", "u", desc="keep"), "keep")

    def test_article_text_reads_only_the_release(self):
        page = ("<html><nav><p>Menu menu menu menu menu menu menu menu menu menu</p></nav>"
                "<div id='article'><p>The Federal Reserve Board on Tuesday released the minutes of its meetings.</p>"
                "<script>var x = 'not this one, it is a script block';</script>"
                "<p>For media inquiries, please email the press office or call us.</p></div>"
                "<footer><p>Footer footer footer footer footer footer footer footer</p></footer></html>")
        self.assertEqual(sources.article_text("fed", page),
                         "The Federal Reserve Board on Tuesday released the minutes of its meetings.")


if __name__ == "__main__":
    unittest.main()


class MoomooTest(unittest.TestCase):
    def test_dedupes_and_maps_rows(self):
        row = {"title": "Nvidia beats", "url": "https://m.example/1", "publish_time": "1764547200",
               "source": "Benzinga", "related_securities": ["NVDA.US"]}
        items = sources.fetch_moomoo(search=lambda kw: [row])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["published_at"], "2025-12-01T00:00:00+00:00")
        self.assertIn("Related: NVDA", items[0]["description"])

    def test_raises_when_every_search_fails(self):
        def boom(kw):
            raise RuntimeError("OpenD down")
        with self.assertRaises(RuntimeError):
            sources.fetch_moomoo(search=boom)


class FinnhubTest(unittest.TestCase):
    def test_keeps_only_headlines_naming_the_company(self):
        import os
        conn = sqlite3.connect(":memory:")
        conn.executescript((ROOT / "schema.sql").read_text())
        import store
        store.migrate(conn)
        news = [{"id": 1, "headline": "Apple unveils new iPhone", "url": "https://n.example/1", "summary": "s",
                 "datetime": 1764547200, "source": "Yahoo"},
                {"id": 2, "headline": "Best 3 ETFs to buy for 2027", "url": "https://n.example/2", "datetime": 1764547200},
                {"id": 3, "headline": "Apple supplier news", "url": "https://n.example/3", "datetime": 1764547200,
                 "source": "Reuters"}]
        class R:
            def raise_for_status(self): pass
            def json(self): return news
        with mock.patch.dict(os.environ, {"FINNHUB_API_KEY": "k"}):
            items = sources.fetch_finnhub(50, conn, get=lambda p: R() if p["symbol"] == "AAPL" else R.__new__(R),
                                          sleep=lambda s: None, resolve=lambda u: u + "?real")
        aapl = [i for i in items if i["title"] == "Apple unveils new iPhone"]
        self.assertTrue(aapl)
        self.assertEqual(aapl[0]["url"], "https://n.example/1?real")
        self.assertFalse(any("ETFs" in i["title"] or i["url"].endswith("/3") for i in items))
