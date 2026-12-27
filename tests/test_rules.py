"""Tests for the pure rules in bot.rules."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import TestCase, main
from unittest.mock import patch

from bot.rules import (
    Row, all_in_cost, clip_qty, clip_usd, limit_price, near_usd, pick,
    quiet_side, theme,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def make_row(
    symbol="TEST-YES.POLYMARKET",
    *,
    slug="test-market",
    side="YES",
    question="Will the ceasefire continue?",
    token="tok-1",
    end=None,
    game_start=None,
    bid=None,
    ask=Decimal("0.88"),
    asks=None,
    theme_name="other",
):
    if end is None:
        end = NOW + timedelta(hours=24)
    if bid is None:
        bid = ask - Decimal("0.005")
    if asks is None:
        asks = [(ask, Decimal("20000"))]
    return Row(
        slug, symbol, side, question, token, end, game_start, bid, ask,
        asks, theme_name,
    )


class QuietSideTests(TestCase):
    def test_guide_fixtures(self):
        strike = "US strike on Cuba by December 31?"
        self.assertEqual(quiet_side(strike), "NO")
        ceasefire = "Israel x Iran ceasefire continues through December 31?"
        self.assertEqual(quiet_side(ceasefire), "YES")
        ai = "Will Google have the best AI model at the end of December 2026?"
        self.assertIsNone(quiet_side(ai))

    def test_yes_precedence_and_case(self):
        question = "Will the ceasefire CONTINUE to the end of the month?"
        self.assertEqual(quiet_side(question), "YES")
        self.assertEqual(quiet_side("Remain in office?"), "YES")
        self.assertEqual(quiet_side("Is X still CEO?"), "YES")

    def test_none_precedence_and_phrases(self):
        self.assertIsNone(quiet_side("Will X win the vote by Friday?"))
        self.assertIsNone(quiet_side("Will A vs B happen before June?"))
        self.assertIsNone(quiet_side("Will there be a meeting by Friday?"))
        self.assertIsNone(quiet_side("o/u 2.5 in 2026?"))
        self.assertIsNone(quiet_side("Will it reach the end of season?"))

    def test_no_phrases_and_other(self):
        for question in [
            "Will X happen by Friday?",
            "Will X happen before June?",
            "Will X happen in 2026?",
            "Will X happen in December?",
            "Will X happen this year?",
            "Will X be out?",
        ]:
            self.assertEqual(quiet_side(question), "NO")
        self.assertIsNone(quiet_side("Will X happen?"))


class ThemeTests(TestCase):
    def test_guide_and_live_themes(self):
        cases = {
            "us-strike-on-cuba": "cuba",
            "canel-successor": "cuba",
            "iran-ceasefire": "iran",
            "strait-of-hormuz": "iran",
            "export-controls-2026": "chip",
            "ai-chip-licensing": "chip",
            "bitcoin-new-high": "btc",
            "best-ai-model": "ai",
        }
        for slug, expected in cases.items():
            self.assertEqual(theme(slug), expected)

    def test_first_match_fallback_and_case(self):
        self.assertEqual(theme("cuba-iran"), "cuba")
        self.assertEqual(theme("bitcoin-best-ai"), "btc")
        self.assertEqual(theme("ai-chip-bitcoin"), "chip")
        self.assertEqual(theme("some-other-slug"), "some-other-slug")
        self.assertEqual(theme("CUBA-VOTE"), "cuba")


class CostAndLimitTests(TestCase):
    def test_cost_fixtures(self):
        expected = {
            "0.88": "0.8872",
            "0.912": "0.9179",
            "0.29": "0.3023",
        }
        for ask, want in expected.items():
            got = all_in_cost(Decimal(ask)).quantize(Decimal("0.0001"))
            self.assertEqual(got, Decimal(want))

    def test_limit_and_qty_fixtures(self):
        limit = limit_price(Decimal("0.885"), Decimal("0.001"))
        self.assertEqual(limit, Decimal("0.895"))
        self.assertEqual(clip_qty(Decimal("2000"), limit), Decimal("2222.96"))
        limit2 = limit_price(Decimal("0.29"), Decimal("0.001"))
        self.assertEqual(limit2, Decimal("0.300"))
        self.assertEqual(clip_qty(Decimal("552"), limit2), Decimal("1777.77"))

    def test_limit_rounds_down_and_caps(self):
        for ask, inc, want in [("0.885", "0.01", "0.89"),
                               ("0.999", "0.01", "0.99"),
                               ("0.995", "0.001", "0.999"),
                               ("0.881", "0.01", "0.89")]:
            got = limit_price(Decimal(ask), Decimal(inc))
            self.assertEqual(got, Decimal(want))

    def test_near_usd_includes_cap_and_accepts_dicts(self):
        asks = [(Decimal("0.885"), Decimal("100")),
                (Decimal("0.895"), Decimal("50")),
                (Decimal("0.896"), Decimal("1000"))]
        self.assertEqual(near_usd(asks, Decimal("0.885")),
                         Decimal("133.25"))
        self.assertEqual(near_usd([], Decimal("0.885")), Decimal("0"))
        dict_asks = [{"price": "0.885", "size": "10"}]
        self.assertEqual(near_usd(dict_asks, Decimal("0.885")),
                         Decimal("8.850"))

    def test_clip_usd_bounds(self):
        for near, left, want in [("5000", "10000", "2000"),
                                 ("100", "10000", "250"),
                                 ("5000", "1200", "1200"),
                                 ("5000", "100", "100")]:
            got = clip_usd(Decimal(near), Decimal(left))
            self.assertEqual(got, Decimal(want))

    def test_clip_qty_floors_to_cents(self):
        self.assertEqual(clip_qty(Decimal("10"), Decimal("0.5")),
                         Decimal("19.51"))
        exact = clip_qty(Decimal("512.5"), Decimal("0.5"))
        self.assertEqual(str(exact), "1000.00")


class PickTests(TestCase):
    def test_base_slots_and_wrong_side(self):
        row = make_row()
        for slot in ("S1", "S2", "S3"):
            self.assertEqual(pick([row], slot, set(), NOW, None), row)
        self.assertIsNone(pick([make_row(side="NO")], "S1", set(), NOW, None))
        s4 = make_row(
            symbol="S4-NO.POLYMARKET",
            side="NO",
            ask=Decimal("0.29"),
            question="US strike on Cuba by December 31?",
            theme_name="cuba",
        )
        self.assertEqual(pick([s4], "S4", set(), NOW, None), s4)
        self.assertIsNone(pick([row], "S4", set(), NOW, None))

    def test_used_theme_and_spread(self):
        row = make_row(theme_name="cuba")
        self.assertIsNone(pick([row], "S1", {"cuba"}, NOW, None))
        other = make_row(symbol="A-YES.POLYMARKET", theme_name="iran")
        picked = pick([row, other], "S1", {"cuba"}, NOW, None)
        self.assertEqual(picked, other)
        bad = make_row(bid=Decimal("0.849"))
        self.assertIsNone(pick([bad], "S1", set(), NOW, None))
        ok = make_row(bid=Decimal("0.85"))
        self.assertEqual(pick([ok], "S1", set(), NOW, None), ok)

    def test_base_end_window(self):
        short = make_row(end=NOW + timedelta(hours=11))
        self.assertIsNone(pick([short], "S1", set(), NOW, None))
        exact = make_row(end=NOW + timedelta(hours=12))
        self.assertEqual(pick([exact], "S1", set(), NOW, None), exact)
        last = make_row(end=datetime(2027, 1, 2, 11, 47, tzinfo=UTC))
        self.assertEqual(pick([last], "S1", set(), NOW, None), last)
        late = make_row(end=datetime(2027, 1, 2, 11, 48, tzinfo=UTC))
        self.assertIsNone(pick([late], "S1", set(), NOW, None))

    def test_band_boundaries_and_equal_top(self):
        row = make_row()
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.80")):
            self.assertEqual(pick([row], "S1", set(), NOW, None), row)
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.96")):
            self.assertIsNone(pick([row], "S1", set(), NOW, None))
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.19")):
            self.assertIsNone(pick([row], "S4", set(), NOW, None))
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.80")):
            self.assertIsNone(pick([row], "S4", set(), NOW, None))
        s5 = make_row(question="Will A vs B happen?", ask=Decimal("0.68"))
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.85")):
            self.assertEqual(pick([s5], "S5", set(), NOW, None), s5)
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.86")):
            self.assertIsNone(pick([s5], "S5", set(), NOW, None))

    def test_s5_window_second_date_and_cap(self):
        base = dict(question="Will A vs B happen?", ask=Decimal("0.68"))
        row = make_row(side="NO", **base)
        self.assertEqual(pick([row], "S5", set(), NOW, None), row)
        for delta in (timedelta(minutes=29), timedelta(hours=36, seconds=1)):
            bad = make_row(end=NOW + delta, **base)
            self.assertIsNone(pick([bad], "S5", set(), NOW, None))
        for delta in (timedelta(minutes=30), timedelta(hours=36)):
            good = make_row(end=NOW + delta, **base)
            self.assertEqual(pick([good], "S5", set(), NOW, None), good)
        self.assertIsNone(pick([row], "S5", set(), NOW, date(2026, 12, 28)))
        later = make_row(end=datetime(2026, 12, 29, 0, 0, tzinfo=UTC), **base)
        picked = pick([later], "S5", set(), NOW, date(2026, 12, 28))
        self.assertEqual(picked, later)
        now2 = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)
        ok = make_row(end=datetime(2026, 12, 31, 20, 0, tzinfo=UTC), **base)
        capped = make_row(end=datetime(2026, 12, 31, 21, 0, tzinfo=UTC), **base)
        self.assertEqual(pick([ok], "S5", set(), now2, None), ok)
        self.assertIsNone(pick([capped], "S5", set(), now2, None))

    def test_roll_filter_window_and_sort(self):
        now = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)
        base = dict(question="Will A vs B happen?", ask=Decimal("0.68"))
        row = make_row(end=datetime(2027, 1, 2, 10, 0, tzinfo=UTC), **base)
        self.assertEqual(pick([row], "ROLL", set(), now, None), row)
        for end in (
            datetime(2027, 1, 1, 23, 0, tzinfo=UTC),
            datetime(2027, 1, 3, 10, 0, tzinfo=UTC),
        ):
            bad = make_row(end=end, **base)
            self.assertIsNone(pick([bad], "ROLL", set(), now, None))
        near = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
        short = make_row(end=near + timedelta(minutes=29), **base)
        edge = make_row(end=near + timedelta(minutes=30), **base)
        self.assertIsNone(pick([short], "ROLL", set(), near, None))
        self.assertEqual(pick([edge], "ROLL", set(), near, None), edge)
        last = make_row(end=datetime(2027, 1, 2, 20, 0, tzinfo=UTC), **base)
        after = make_row(end=datetime(2027, 1, 2, 20, 1, tzinfo=UTC), **base)
        self.assertEqual(pick([last], "ROLL", set(), near, None), last)
        self.assertIsNone(pick([after], "ROLL", set(), near, None))

    def test_sort_ties_and_depth(self):
        cheap = make_row(symbol="Z-YES.POLYMARKET", ask=Decimal("0.88"))
        pricey = make_row(symbol="A-YES.POLYMARKET", ask=Decimal("0.883"))
        self.assertEqual(pick([pricey, cheap], "S1", set(), NOW, None), cheap)
        a = make_row(symbol="A-YES.POLYMARKET")
        b = make_row(symbol="B-YES.POLYMARKET")
        self.assertEqual(pick([b, a], "S1", set(), NOW, None), a)
        deep = make_row(
            ask=Decimal("0.80"),
            asks=[(Decimal("0.80"), Decimal("6250"))],
        )
        self.assertEqual(pick([deep], "S1", set(), NOW, None), deep)
        shallow = make_row(
            ask=Decimal("0.80"),
            asks=[(Decimal("0.80"), Decimal("6249.99"))],
        )
        self.assertIsNone(pick([shallow], "S1", set(), NOW, None))
        q = "Will A vs B happen?"
        near = make_row(symbol="A-YES.POLYMARKET", question=q,
                        ask=Decimal("0.68"))
        mid = make_row(symbol="Z-YES.POLYMARKET", question=q,
                       ask=Decimal("0.69"))
        self.assertEqual(pick([near, mid], "S5", set(), NOW, None), mid)
        twin = make_row(symbol="B-YES.POLYMARKET", question=q,
                        ask=Decimal("0.68"))
        self.assertEqual(pick([twin, near], "S5", set(), NOW, None), near)

    def test_game_entry_and_effective_end(self):
        base = dict(question="Will A vs B happen?", ask=Decimal("0.68"))
        for minutes, present in ((9, False), (10, True)):
            start = NOW + timedelta(minutes=minutes)
            game = make_row(
                game_start=start, end=start + timedelta(hours=4), **base
            )
            got = pick([game], "S5", set(), NOW, None)
            self.assertEqual(got is not None, present)
        for hours in (7, 8):
            start = NOW + timedelta(hours=hours)
            game = make_row(game_start=start, end=NOW + timedelta(hours=48))
            got = pick([game], "S1", set(), NOW, None)
            self.assertEqual(got is not None, hours == 8)

    def test_empty_and_unknown_slot(self):
        self.assertIsNone(pick([], "S1", set(), NOW, None))
        with self.assertRaises(ValueError):
            pick([], "S9", set(), NOW, None)


if __name__ == "__main__":
    main()
