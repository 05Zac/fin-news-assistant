import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
import agent_pm  # noqa: E402


def row(i, **kw):
    r = {"id": i, "source": "investinglive", "title": f"Headline {i}", "url": f"https://x.example/{i}",
         "symbols": "USD,XAU", "is_stale": 0, "via_fallback": 0, "also_seen_in": None}
    r.update(kw)
    return r


class DigestTest(unittest.TestCase):
    def test_same_layout_with_and_without_ai(self):
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        rows = [row(i) for i in range(12)]
        ai = agent_pm.build_summary(rows, ["Gold slips"], "Live: XAU $1", now)
        stub = agent_pm.build_summary(rows, [], "Live: XAU $1", now)
        heads = lambda t: [l for l in t.splitlines() if l.startswith("**")]  # noqa: E731
        self.assertEqual(heads(ai), heads(stub))
        self.assertIn("- [Headline 0](<https://x.example/0>) `USD, XAU`", ai)
        self.assertIn("unavailable", stub)

    def test_long_digest_split_on_lines_never_cut(self):
        text = "\n".join(f"- line {i} " + "x" * 90 for i in range(60))
        parts = agent_pm.split_message(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 2000 for p in parts))
        self.assertEqual("\n".join(parts), text)


    def test_calendar_rows_not_in_headlines(self):
        rows = [row(0, source="forexfactory", title="Calendar: CPI"), row(1)]
        out = agent_pm.build_summary(rows, [], None, datetime(2026, 12, 7, tzinfo=timezone.utc))
        self.assertNotIn("Calendar: CPI", out)
        self.assertIn("Headline 1", out)


class TemplateTest(unittest.TestCase):
    rows = [row(1, title="Gold climbs to 3,795.90 on Iran strikes"),
            row(2, title="Calendar: Trade Balance (USD)", source="forexfactory"),
            row(3, title="Dollar steady after payrolls"),
            row(4, title="Nvidia slides 8% as AI rout deepens")]

    def test_slots_rendered_from_headlines(self):
        text = ("USD | 3 | flat | payrolls offset by Fed caution\n"
                "**Gold** | 1, 9 | up | safe-haven demand on Iran strikes\n"
                "Stocks | 4,2 | down | AI selloff hits chipmakers by 8%\n"   # digits in why: dropped
                "Rates & central banks | none | - | -\n"
                "Watch | 2 | - | US trade data next</arg_value></tool_call>\n"
                "Gold | 3 | down | duplicate ignored")
        pts = agent_pm.parse_slots(text, self.rows)
        self.assertEqual([p.split(":**")[0] for p in pts], [f"**{s}" for s in agent_pm.SUMMARY_SLOTS])
        self.assertEqual(pts[1], "**Gold:** \u25b2 safe-haven demand on Iran strikes\n"
                                 "  - [Gold climbs to 3,795.90 on Iran strikes](<https://x.example/1>)")
        self.assertEqual(pts[2], "**Stocks:** \u25bc\n  - [Nvidia slides 8% as AI rout deepens](<https://x.example/4>)")
        self.assertEqual(pts[3], "**Rates & central banks:** No major news.")
        self.assertIn("Calendar: Trade Balance", pts[5])
        self.assertTrue(pts[5].startswith("**Watch:** US trade data next\n"))

    def test_template_ignored_returns_nothing(self):
        self.assertEqual(agent_pm.parse_slots("- USD firmer\n- Gold up", self.rows), [])

    def test_prompt_names_every_slot(self):
        import llm
        for slot in agent_pm.SUMMARY_SLOTS:
            self.assertIn(f"{slot} | <", llm._SUMMARY_SYSTEM)
