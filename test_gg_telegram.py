"""Run with:  python -m unittest discover -s tests -v"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gg_telegram as gg  # noqa: E402

CSV = ROOT / "tests" / "fixtures" / "edge-cases.csv"  # hand-made edge cases (fictional)
REGISTER = ROOT / "tests" / "fixtures" / "register-snapshot.csv"
REAL_XLSX = ROOT / "data" / "gambleguru-sample-bonuses.xlsx"  # the file from the brief
REAL_CSV = ROOT / "data" / "gambleguru-sample-bonuses.csv"


def run_generate(out, register=True):
    args = ["--out", str(out), "generate", "--csv", str(CSV), "--week-ending", "2026-11-23"]
    if register:
        args += ["--register", str(REGISTER)]
    gg.main(args)
    return gg.Queue(Path(out) / "queue.json")


class FakeTelegram:
    def __init__(self):
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}


class Parsing(unittest.TestCase):
    def test_wagering(self):
        self.assertEqual(gg.parse_wagering("10x bonus"), (10.0, "bonus"))
        self.assertEqual(gg.parse_wagering("40x deposit+bonus"), (40.0, "deposit+bonus"))
        self.assertEqual(gg.parse_wagering("No wagering")[0], 0.0)
        self.assertEqual(gg.parse_wagering("0x (no wagering)")[0], 0.0)
        self.assertEqual(gg.parse_wagering("x10")[0], 10.0)
        self.assertEqual(gg.parse_wagering(""), (None, None))
        self.assertEqual(gg.parse_wagering("ask support"), (None, None))

    def test_ranks_and_markets(self):
        self.assertEqual(gg.parse_rank(" 11"), 11)
        self.assertIsNone(gg.parse_rank("n/a"))
        self.assertEqual(gg.parse_markets("UK, IE"), {"UK", "IE"})
        self.assertEqual(gg.parse_markets("United Kingdom"), {"UK"})

    def test_lint(self):
        self.assertEqual(set(gg.lint("Risk-free bet, hurry!")), {"risk-free", "hurry"})
        self.assertEqual(gg.lint("100% match up to £50"), [])


class Generate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = run_generate(self.tmp.name)
        self.offers = {d.title.replace(" welcome offer", ""): d for d in self.q.drafts if d.kind == "offer"}
        self.movers = next(d for d in self.q.drafts if d.kind == "movers")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unlicensed_and_problem_licences_skipped(self):
        for name in ["RedKite Casino", "Lucky Lantern", "Mirage Palace", "Starboard Slots", "Emerald Isle Bet"]:
            self.assertNotIn(name, self.offers)
            self.assertNotIn(name, self.movers.text)

    def test_over_cap_wagering_drafted_but_locked(self):
        d = self.offers["Thistle Play"]
        ok, msg = gg.approve(self.q, d.id, "tester")
        self.assertFalse(ok)
        self.assertIn("above the legal cap", msg)
        d.text = d.text.replace("35x winnings", "10x winnings")  # reviewer checked the live T&Cs
        ok, _ = gg.approve(self.q, d.id, "tester")
        self.assertTrue(ok)

    def test_every_post_has_required_lines(self):
        for d in self.q.drafts:
            self.assertIn("18+", d.text)
            self.assertIn("0808 8020 133", d.text)
            self.assertEqual(d.status, "pending")
        for d in self.offers.values():
            for label in ("Wagering:", "Min deposit:", "Expires:", "Licence:"):
                self.assertIn(label, d.text)

    def test_missing_data_not_invented(self):
        self.assertIn("Expires: <i>not stated", self.offers["Harbour Spins"].text)
        self.assertIn("Wagering: <i>not stated", self.offers["Vantage Sports"].text)
        self.assertIn("10 <i>(currency not stated", self.offers["Crownfield Bingo"].text)
        self.assertNotIn("£10 ", self.offers["Crownfield Bingo"].text.split("Min deposit:")[1].split("\n")[0])

    def test_movers(self):
        t = self.movers.text
        self.assertIn("Northgate Casino: #3 → #1 (▲2)", t)
        self.assertIn("Crownfield Bingo: #6 → #9 (▼3)", t)
        self.assertIn("Pebble Casino: in at #8", t)

    def test_rerun_does_not_duplicate(self):
        n = len(self.q.drafts)
        q2 = run_generate(self.tmp.name)
        self.assertEqual(len(q2.drafts), n)


class Approval(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = run_generate(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def draft(self, prefix):
        return next(d for d in self.q.drafts if d.title.startswith(prefix))

    def test_pressure_wording_blocks_approval_until_edited(self):
        d = self.draft("Vantage")
        ok, msg = gg.approve(self.q, d.id, "tester")
        self.assertFalse(ok)
        d.text = d.text.replace("Risk-free first bet up to £20 – hurry!", "First bet refund up to £20 (see T&amp;Cs)")
        ok, _ = gg.approve(self.q, d.id, "tester")
        self.assertTrue(ok)

    def test_publish_refuses_unapproved(self):
        d = self.draft("Northgate")
        with self.assertRaises(RuntimeError):
            gg.publish_one(FakeTelegram(), "@chan", d, self.q)

    def test_telegram_buttons_flow(self):
        tg = FakeTelegram()
        sent = gg.send_for_review(tg, "-100review", self.q)
        self.assertEqual(sent, len(self.q.drafts))
        d = self.draft("Northgate")
        cb = {"id": "cb1", "from": {"id": 42, "username": "editor"}, "data": f"approve:{d.id}",
              "message": {"chat": {"id": -100}, "message_id": 7}}
        # Non-admin press is ignored
        gg.handle_callback(tg, self.q, {**cb, "from": {"id": 99}}, {"42"}, "@chan")
        self.assertEqual(d.status, "pending")
        # Admin press approves and publishes to the channel
        gg.handle_callback(tg, self.q, cb, {"42"}, "@chan")
        self.assertEqual(d.status, "published")
        channel_posts = [p for m, p in tg.calls if m == "sendMessage" and p.get("chat_id") == "@chan"]
        self.assertEqual(len(channel_posts), 1)
        saved = json.loads((Path(self.tmp.name) / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual(next(x for x in saved if x["id"] == d.id)["decided_by"], "telegram:editor")


class RealFile(unittest.TestCase):
    """The data file supplied with the task (xlsx with a title row, licence names without numbers)."""
    def run_file(self, path):
        with tempfile.TemporaryDirectory() as tmp:
            gg.main(["--out", tmp, "generate", "--csv", str(path), "--week-ending", "2026-11-23"])
            return gg.Queue(Path(tmp) / "queue.json").drafts

    def test_xlsx_and_csv_give_same_drafts(self):
        a = [(d.title, d.text) for d in self.run_file(REAL_XLSX)]
        b = [(d.title, d.text) for d in self.run_file(REAL_CSV)]
        self.assertEqual(a, b)

    def test_expected_posts_and_skips(self):
        drafts = self.run_file(REAL_XLSX)
        offers = {d.title.replace(" welcome offer", ""): d for d in drafts if d.kind == "offer"}
        self.assertEqual(set(offers), {"Lumen Spins", "Harbour Bet Casino", "Northgate Slots", "Copper Crown"})
        self.assertEqual(offers["Copper Crown"].blockers, ["35x bonus"])
        self.assertEqual([n for n, d in offers.items() if d.blockers], ["Copper Crown"])
        lumen = offers["Lumen Spins"].text
        self.assertIn("Expires: 30 days", lumen)          # unit comes from the expiry_days header
        self.assertIn("Licence: UKGC", lumen)
        self.assertIn("£1,000 of bets", lumen)
        self.assertTrue(any("no licence number" in w for w in offers["Lumen Spins"].warnings))
        self.assertIn("Wagering: No wagering", offers["Harbour Bet Casino"].text)

    def test_movers_keep_licensed_operator_with_held_offer(self):
        movers = next(d for d in self.run_file(REAL_XLSX) if d.kind == "movers").text
        self.assertIn("Copper Crown: #6 → #9 (▼3)", movers)   # licensed; its offer draft is locked for 35x
        self.assertIn("Lumen Spins: #4 → #2 (▲2)", movers)
        self.assertIn("Northgate Slots: in at #8", movers)
        for name in ["Velvet Reels", "Pixel Palace", "Orbit Coin Casino", "Shamrock Play"]:
            self.assertNotIn(name, movers)


class MarketsTrackingAI(unittest.TestCase):
    def setUp(self):
        self.cfg = gg.load_market("UK")
        raw = {"_line": 2, "operator": "Northgate Casino", "market": "UK", "licence": "UKGC account 99901",
               "welcome_offer": "100% match up to £50", "wagering": "10x bonus", "min_deposit": "£10",
               "expiry": "30 days", "rank_last_week": "3", "rank_this_week": "1",
               "review_url": "https://gambleguru.example/uk/reviews/northgate-casino"}
        self.row = gg.check_row(raw, self.cfg, None)

    def test_unfinished_market_refused(self):
        with self.assertRaises(SystemExit):
            gg.load_market("_template")
        with self.assertRaises(SystemExit):
            gg.load_market("BR")

    def test_review_link_is_utm_tagged(self):
        text = gg.build_offer_post(self.row, self.cfg, "fine-print-uk-2026-11-23")
        self.assertIn("utm_source=telegram", text)
        self.assertIn("utm_campaign=fine-print-uk-2026-11-23", text)
        self.assertIn("utm_content=offer-northgate-casino", text)

    def test_ai_hook_kept_when_clean(self):
        good = lambda system, prompt: "Low wagering on this one: check the 30-day expiry before you opt in."
        line, note = gg.ai_hook(self.row, self.cfg, good)
        self.assertIsNotNone(line)
        self.assertIn(line, gg.build_offer_post(self.row, self.cfg, hook=line))

    def test_ai_hook_rejects_invented_numbers_and_hype(self):
        for bad in ["Turn £50 into £1,000 this week!", "Risk-free fun, hurry!", "Big offer\nsecond line"]:
            line, note = gg.ai_hook(self.row, self.cfg, lambda s, p, b=bad: b)
            self.assertIsNone(line, bad)
            self.assertIn("rejected", note)

    def test_ai_failure_never_blocks(self):
        def boom(s, p):
            raise OSError("no network")
        line, note = gg.ai_hook(self.row, self.cfg, boom)
        self.assertIsNone(line)
        self.assertIn("skipped", note)


if __name__ == "__main__":
    unittest.main()
