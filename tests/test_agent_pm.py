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
    def test_points_normalised_from_any_model_style(self):
        text = "Live: USD 1.0\n## Summary\n**Key**\n* **USD** firmer\n1. Gold slips\n• Oil flat\nnot a bullet"
        self.assertEqual(agent_pm.clean_points(text), ["USD firmer", "Gold slips", "Oil flat"])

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


if __name__ == "__main__":
    unittest.main()


class SlotsTest(unittest.TestCase):
    def test_points_follow_fixed_slots(self):
        text = "- Gold: up on soft jobs\n- USD: weaker after NFP\n- Watch: CPI Tuesday\n- Stocks: Nvidia slips"
        pts = agent_pm.clean_points(text)
        self.assertEqual([p.split(":**")[0] for p in pts], [f"**{s}" for s in agent_pm.SUMMARY_SLOTS])
        self.assertEqual(pts[0], "**USD:** weaker after NFP")
        self.assertEqual(pts[3], "**Rates & central banks:** No major news.")

    def test_prompt_names_every_slot(self):
        import llm
        for slot in agent_pm.SUMMARY_SLOTS:
            self.assertIn(f"- {slot}:", llm._SUMMARY_SYSTEM)

    def test_calendar_rows_not_in_headlines(self):
        rows = [row(0, source="forexfactory", title="Calendar: CPI"), row(1)]
        out = agent_pm.build_summary(rows, [], None, datetime(2026, 12, 7, tzinfo=timezone.utc))
        self.assertNotIn("Calendar: CPI", out)
        self.assertIn("Headline 1", out)


class GroundTest(unittest.TestCase):
    def test_points_link_their_sources_and_unsourced_dropped(self):
        rows = [row(1, title="Gold rises after weak payrolls"), row(2, title="Fed holds rates")]
        pts = agent_pm.ground_points(["**Gold:** Gold up on soft jobs [1]", "**USD:** Dollar firm",
                                      "**Watch:** No major news."], rows)
        self.assertEqual(pts[0], "**Gold:** Gold up on soft jobs. [#1](<https://x.example/1>)")
        self.assertEqual(pts[1], "**USD:** No sourced news.")
        self.assertEqual(pts[2], "**Watch:** No major news.")


class LooseLayoutTest(unittest.TestCase):
    def test_label_lines_without_bullets(self):
        text = "USD: firmer [1]\n**Gold:** up [2]\nStocks: down [3]\nsome chatter"
        self.assertEqual(agent_pm.clean_points(text)[:3],
                         ["**USD:** firmer [1]", "**Gold:** up [2]", "**Stocks:** down [3]"])
