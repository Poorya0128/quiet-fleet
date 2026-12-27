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

VERIFIED = {
    "strike": (
        "us-strike-on-cuba-by-december-31", "NO", "cuba",
        "US strike on Cuba by December 31?",
    ),
    "huang": (
        "will-4-jensen-huang-affairs-be-reported-by-december-31",
        "YES", "huang",
        "Will 4 Jensen Huang affairs be reported by December 31?",
    ),
    "ceasefire": (
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130",
        "YES", "iran",
        "US x Iran effective ceasefire continues through December 31?",
    ),
    "bitcoin": (
        "will-satoshi-move-any-bitcoin-by-june-30-2027", "NO", "btc",
        "Will Satoshi move any Bitcoin by June 30 2027?",
    ),
    "chip": (
        "will-ai-chip-export-licensing-become-law-this-year", "NO", "chip",
        "Will AI chip export licensing become law this year?",
    ),
    "israel": (
        "israel-x-iran-ceasefire-continues-through-december-28", "YES",
        "iran", "Israel x Iran ceasefire continues through December 28?",
    ),
}


def make_row(
    kind="strike",
    *,
    slug=None,
    symbol=None,
    side=None,
    question=None,
    token="tok-1",
    end=None,
    game_start=None,
    bid=None,
    ask=None,
    asks=None,
    theme_name=None,
    event_slug="",
):
    base_slug, base_side, base_theme, base_question = VERIFIED[kind]
    slug = base_slug if slug is None else slug
    side = base_side if side is None else side
    theme_name = base_theme if theme_name is None else theme_name
    question = base_question if question is None else question
    if symbol is None:
        symbol = f"{kind.upper()}-{side}.POLYMARKET"
    if ask is None:
        ask = Decimal("0.88")
    ask = Decimal(str(ask))
    if end is None:
        end = NOW + timedelta(hours=24)
    if bid is None:
        bid = ask - Decimal("0.005")
    bid = Decimal(str(bid))
    if asks is None:
        asks = [(ask, Decimal("20000"))]
    return Row(
        slug, symbol, side, question, token, end, game_start, bid, ask,
        asks, theme_name, event_slug,
    )


class QuietSideTests(TestCase):
    def test_guide_fixtures(self):
        strike = "US strike on Cuba by December 31?"
        self.assertEqual(quiet_side(strike), "NO")
        ceasefire = "Israel x Iran ceasefire continues through December 31?"
        self.assertEqual(quiet_side(ceasefire), "YES")
        ai = "Will Google have the best AI model at the end of December 2026?"
        self.assertIsNone(quiet_side(ai))

    def test_yes_precedence_and_word_boundaries(self):
        question = "Will the ceasefire CONTINUE to the end of the month?"
        self.assertEqual(quiet_side(question), "YES")
        self.assertEqual(quiet_side("Remain in office?"), "YES")
        self.assertEqual(quiet_side("Is X still CEO?"), "YES")
        self.assertIsNone(quiet_side("Will X discontinue the service?"))
        self.assertIsNone(quiet_side("Will X be remaining in office?"))

    def test_none_precedence_and_phrases(self):
        self.assertIsNone(quiet_side("Will X win the vote by Friday?"))
        self.assertIsNone(quiet_side("Will A vs B happen before June?"))
        self.assertIsNone(quiet_side("Will there be a meeting by Friday?"))
        self.assertIsNone(quiet_side("o/u 2.5 in 2026?"))
        self.assertIsNone(quiet_side("Will it reach the end of season?"))

    def test_by_end_of_december_is_no_not_dropped(self):
        self.assertEqual(
            quiet_side("Will the ceasefire hold by end of December?"), "NO"
        )

    def test_negative_phrasing_with_by_is_rejected(self):
        self.assertIsNone(
            quiet_side("Will X not happen by December 31?")
        )
        self.assertIsNone(
            quiet_side("Will there be no deal by Friday?")
        )

    def test_counting_buckets_are_rejected(self):
        for question in [
            "Will 4 Jensen Huang affairs be reported by December 31?",
            "Will 3 or more rate cuts happen by December 31?",
            "How many seats will the party win by December 31?",
            "Will exactly 2 storms form in 2026?",
        ]:
            self.assertIsNone(quiet_side(question))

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
    def test_guide_and_expanded_live_themes(self):
        cases = {
            "us-strike-on-cuba": "cuba",
            "canel-successor": "cuba",
            "iran-ceasefire": "iran",
            "strait-of-hormuz": "iran",
            "export-controls-2026": "chip",
            "ai-chip-licensing": "chip",
            "bitcoin-new-high": "btc",
            "best-ai-model": "ai",
            "jensen-huang-out": "huang",
            "nvidia-ceo": "huang",
            "houthis-strike": "houthi",
            "taiz-front": "houthi",
            "yemen-talks": "houthi",
        }
        for slug, expected in cases.items():
            self.assertEqual(theme(slug), expected)

    def test_first_match_fallback_event_and_case(self):
        self.assertEqual(theme("cuba-iran"), "cuba")
        self.assertEqual(theme("bitcoin-best-ai"), "btc")
        self.assertEqual(theme("ai-chip-bitcoin"), "chip")
        self.assertEqual(theme("some-other-slug"), "some-other-slug")
        self.assertEqual(theme("CUBA-VOTE"), "cuba")
        self.assertEqual(
            theme("will-5-affairs-happen", "huang-event-bucket"), "huang"
        )
        self.assertEqual(
            theme("bucket-a", "shared-gamma-event"), "shared-gamma-event"
        )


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

    def test_one_cent_increment_fixture(self):
        limit = limit_price(Decimal("0.885"), Decimal("0.01"))
        self.assertEqual(limit, Decimal("0.89"))
        self.assertEqual(clip_qty(Decimal("2000"), limit), Decimal("2234.89"))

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
    def test_verified_side_matching(self):
        strike = make_row("strike", ask="0.88")
        self.assertEqual(pick([strike], "S1", set(), NOW, None), strike)
        wrong = make_row("strike", ask="0.88", side="YES")
        self.assertIsNone(pick([wrong], "S1", set(), NOW, None))
        unverified = make_row("strike", ask="0.88", slug="unknown-slug")
        self.assertIsNone(pick([unverified], "S1", set(), NOW, None))

    def test_used_theme_and_spread_limits(self):
        row = make_row("strike")
        self.assertIsNone(pick([row], "S1", {"cuba"}, NOW, None))
        other = make_row("huang", ask="0.88", theme_name="huang")
        picked = pick([row, other], "S1", {"cuba"}, NOW, None)
        self.assertEqual(picked, other)
        wide = make_row("strike", bid="0.849", ask="0.88")
        self.assertIsNone(pick([wide], "S1", set(), NOW, None))
        edge = make_row("strike", bid="0.86", ask="0.88")
        self.assertEqual(pick([edge], "S1", set(), NOW, None), edge)
        mid_ok = make_row("huang", ask="0.70", bid="0.685")
        self.assertEqual(pick([mid_ok], "S2", set(), NOW, None), mid_ok)
        mid_wide = make_row("huang", ask="0.70", bid="0.684")
        self.assertIsNone(pick([mid_wide], "S2", set(), NOW, None))

    def test_event_slug_grouping_blocks_duplicate_huang(self):
        row = make_row("huang", ask="0.70", theme_name="huang",
                       event_slug="huang-event")
        other = make_row("huang", slug="will-5-huang-affairs", ask="0.70",
                         symbol="HUANG2-YES.POLYMARKET",
                         event_slug="huang-event")
        picked = pick([other], "S2", {"huang-event"}, NOW, None)
        self.assertIsNone(picked)
        self.assertEqual(pick([row], "S2", {"cuba"}, NOW, None), row)

    def test_near_touch_liquidity_floor(self):
        okay = make_row("strike", asks=[(Decimal("0.88"), Decimal("2000"))])
        self.assertEqual(pick([okay], "S1", set(), NOW, None), okay)
        thin = make_row(
            "strike",
            asks=[(Decimal("0.88"), Decimal("1704.54")),
                  (Decimal("0.92"), Decimal("1000000"))],
        )
        self.assertIsNone(pick([thin], "S1", set(), NOW, None))

    def test_base_end_window_is_inclusive_at_bounds(self):
        short = make_row("strike", end=NOW + timedelta(hours=11,
                                                       minutes=59))
        self.assertIsNone(pick([short], "S1", set(), NOW, None))
        exact = make_row("strike", end=NOW + timedelta(hours=12))
        self.assertEqual(pick([exact], "S1", set(), NOW, None), exact)
        last = make_row("strike", end=datetime(2027, 1, 2, 11, 47,
                                               tzinfo=UTC))
        self.assertEqual(pick([last], "S1", set(), NOW, None), last)
        late = make_row("strike", end=datetime(2027, 1, 2, 11, 48,
                                               tzinfo=UTC))
        self.assertIsNone(pick([late], "S1", set(), NOW, None))

    def test_half_open_bands(self):
        row = make_row("strike")
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.80")):
            self.assertEqual(pick([row], "S1", set(), NOW, None), row)
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.95")):
            self.assertIsNone(pick([row], "S1", set(), NOW, None))
        s2 = make_row("huang", ask="0.70")
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.30")):
            self.assertEqual(pick([s2], "S2", set(), NOW, None), s2)
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.76")):
            self.assertIsNone(pick([s2], "S2", set(), NOW, None))
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.29")):
            self.assertIsNone(pick([s2], "S4", set(), NOW, None))
        roll_now = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)
        roll_row = make_row("ceasefire", ask="0.70",
                            end=datetime(2027, 1, 2, 10, 0, tzinfo=UTC))
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.55")):
            self.assertEqual(pick([roll_row], "ROLL", set(), roll_now, None),
                             roll_row)
        with patch("bot.rules.all_in_cost", return_value=Decimal("0.85")):
            self.assertIsNone(
                pick([roll_row], "ROLL", set(), roll_now, None)
            )

    def test_s5_window_second_date_and_cap(self):
        row = make_row("chip", ask="0.68")
        self.assertEqual(pick([row], "S5", set(), NOW, None), row)
        for delta in (timedelta(minutes=29), timedelta(hours=36, seconds=1)):
            bad = make_row("chip", ask="0.68", end=NOW + delta)
            self.assertIsNone(pick([bad], "S5", set(), NOW, None))
        for delta in (timedelta(minutes=30), timedelta(hours=36)):
            good = make_row("chip", ask="0.68", end=NOW + delta)
            self.assertEqual(pick([good], "S5", set(), NOW, None), good)
        same = make_row("chip", ask="0.68",
                        end=datetime(2026, 12, 28, 18, 0, tzinfo=UTC))
        self.assertIsNone(pick([same], "S5", set(), NOW, date(2026, 12, 28)))
        later = make_row("chip", ask="0.68",
                         end=datetime(2026, 12, 29, 0, 0, tzinfo=UTC))
        picked = pick([later], "S5", set(), NOW, date(2026, 12, 28))
        self.assertEqual(picked, later)
        now2 = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)
        ok = make_row("chip", ask="0.68",
                      end=datetime(2026, 12, 31, 20, 0, tzinfo=UTC))
        capped = make_row("chip", ask="0.68",
                          end=datetime(2026, 12, 31, 20, 1, tzinfo=UTC))
        self.assertEqual(pick([ok], "S5", set(), now2, None), ok)
        self.assertIsNone(pick([capped], "S5", set(), now2, None))

    def test_roll_filter_window(self):
        now = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)
        row = make_row("ceasefire", ask="0.68",
                       end=datetime(2027, 1, 2, 10, 0, tzinfo=UTC))
        self.assertEqual(pick([row], "ROLL", set(), now, None), row)
        for end in (
            datetime(2027, 1, 1, 23, 0, tzinfo=UTC),
            datetime(2027, 1, 3, 10, 0, tzinfo=UTC),
        ):
            bad = make_row("ceasefire", ask="0.68", end=end)
            self.assertIsNone(pick([bad], "ROLL", set(), now, None))
        near = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
        short = make_row("ceasefire", ask="0.68",
                         end=near + timedelta(minutes=29))
        edge = make_row("ceasefire", ask="0.68",
                        end=near + timedelta(minutes=30))
        self.assertIsNone(pick([short], "ROLL", set(), near, None))
        self.assertEqual(pick([edge], "ROLL", set(), near, None), edge)
        last = make_row("ceasefire", ask="0.68",
                        end=datetime(2027, 1, 2, 20, 0, tzinfo=UTC))
        after = make_row("ceasefire", ask="0.68",
                         end=datetime(2027, 1, 2, 20, 1, tzinfo=UTC))
        self.assertEqual(pick([last], "ROLL", set(), near, None), last)
        self.assertIsNone(pick([after], "ROLL", set(), near, None))

    def test_sort_ties_and_depth(self):
        cheap = make_row("strike", ask="0.88")
        pricey = make_row("strike", ask="0.883")
        self.assertEqual(pick([pricey, cheap], "S1", set(), NOW, None), cheap)
        a = make_row("strike", symbol="A-NO.POLYMARKET", ask="0.88")
        b = make_row("strike", symbol="B-NO.POLYMARKET", ask="0.88")
        self.assertEqual(pick([b, a], "S1", set(), NOW, None), a)
        near = make_row("huang", ask="0.70")
        far = make_row("ceasefire", ask="0.74")
        self.assertEqual(pick([far, near], "S2", set(), NOW, None), near)
        deeper = make_row(
            "huang", ask="0.70",
            asks=[(Decimal("0.70"), Decimal("100000"))],
        )
        shallow = make_row(
            "huang", ask="0.70",
            asks=[(Decimal("0.70"), Decimal("3000"))],
        )
        self.assertEqual(
            pick([shallow, deeper], "S2", set(), NOW, None), deeper
        )

    def test_game_entry_and_effective_end(self):
        for minutes, present in ((9, False), (10, True)):
            start = NOW + timedelta(minutes=minutes)
            game = make_row(
                "chip", ask="0.68", game_start=start,
                end=start + timedelta(hours=4),
            )
            got = pick([game], "S5", set(), NOW, None)
            self.assertEqual(got is not None, present)
        for hours in (7, 8):
            start = NOW + timedelta(hours=hours)
            game = make_row(
                "strike", ask="0.88", game_start=start,
                end=NOW + timedelta(hours=48),
            )
            got = pick([game], "S1", set(), NOW, None)
            self.assertEqual(got is not None, hours == 8)

    def test_empty_and_unknown_slot(self):
        self.assertIsNone(pick([], "S1", set(), NOW, None))
        with self.assertRaises(ValueError):
            pick([], "S9", set(), NOW, None)


if __name__ == "__main__":
    main()
