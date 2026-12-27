"""Offline tests for fleet assignment, scoring and leader selection."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from bot import fleet, rules, score, state
from bot.const import (
    BASE_ENTRY_END, RF_DAY, RF_FIRST, ROLL_BUY_END, ROLL_FROM,
)
from bot.net import Down
from bot.venue import Refused

UTC = timezone.utc

SLUGS = {
    "iran": (
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130",
        "YES",
    ),
    "cuba": ("us-strike-on-cuba-by-december-31", "NO"),
    "huang": (
        "will-4-jensen-huang-affairs-be-reported-by-december-31", "YES",
    ),
    "chip": (
        "will-ai-chip-export-licensing-become-law-this-year", "NO",
    ),
    "btc": ("will-satoshi-move-any-bitcoin-by-june-30-2027", "NO"),
}


def dt(day, hour=0, minute=0, month=12, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def make_row(
    key, ask, *, end=None, side=None, bid=None, asks=None, theme_name=None,
    event_slug="", symbol=None, token=None, game_start=None,
):
    slug, default_side = SLUGS[key]
    side = side or default_side
    ask_dec = Decimal(str(ask))
    bid_dec = ask_dec - Decimal("0.005") if bid is None else Decimal(
        str(bid)
    )
    if asks is None:
        asks = [(ask_dec, Decimal("5000"))]
    theme_name = key if theme_name is None else theme_name
    symbol = symbol or f"{key.upper()}-{side}.POLYMARKET"
    token = token or f"tok-{symbol}"
    end = dt(29, 12) if end is None else end
    return rules.Row(
        slug=slug, symbol=symbol, side=side,
        question=f"Question for {slug}?", token=token, end=end,
        game_start=game_start, bid=bid_dec, ask=ask_dec, asks=asks,
        theme=theme_name, event_slug=event_slug,
    )


def base_rows():
    return [
        make_row("iran", "0.88"),
        make_row("cuba", "0.60"),
        make_row("huang", "0.70"),
        make_row("chip", "0.50"),
        make_row("btc", "0.65"),
    ]


def valid_instrument(symbol):
    return {
        "symbol": symbol,
        "asset_class": "prediction",
        "tradable": True,
        "resolution_status": "open",
        "price_increment": "0.001",
        "qty_increment": "0.01",
        "min_qty": "0.01",
    }


class FleetBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = os.environ.get("STATE_DIR")

        def restore():
            if old is None:
                os.environ.pop("STATE_DIR", None)
            else:
                os.environ["STATE_DIR"] = old

        self.addCleanup(restore)
        os.environ["STATE_DIR"] = self.tmp.name
        self.state_dir = Path(self.tmp.name)

    def make_states(self, **overrides):
        states = []
        for slot in fleet.SLOTS:
            st = state.defaults(slot)
            st.update(overrides.get(slot, {}))
            states.append(st)
        return states

    def held_states(self, **overrides):
        defaults = {
            "S1": {"phase": "HOLD", "themes": ["iran"]},
            "S2": {"phase": "HOLD", "themes": ["cuba"]},
            "S3": {"phase": "HOLD", "themes": ["huang"]},
            "S4": {"phase": "HOLD", "themes": ["chip"]},
        }
        defaults.update(overrides)
        return self.make_states(**defaults)


class AssignTests(FleetBase):
    def test_s1_to_s5_get_distinct_themes_and_bands(self):
        states = self.make_states()
        changed = fleet.assign(states, base_rows(), dt(28, 0),
                               valid_instrument)
        self.assertEqual([st["slot"] for st in changed], list(fleet.SLOTS))
        themes = [st["theme"] for st in changed]
        self.assertEqual(len(set(themes)), 5)
        s1 = states[0]
        self.assertEqual(s1["band"], ["0.80", "0.95"])
        self.assertEqual(s1["phase"], "BUY")
        self.assertEqual(s1["inc"], "0.001")
        self.assertEqual(s1["c0"], "")
        self.assertEqual(s1["paused_since"], "")
        self.assertEqual(s1["game_start"], "")
        self.assertFalse(s1["base_filled"])
        self.assertIsNone(s1["sell_reason"])
        self.assertIn(s1["theme"], s1["themes"])
        for st in states[1:]:
            self.assertEqual(st["band"], ["0.30", "0.76"])
            self.assertEqual(st["phase"], "BUY")
        s5 = states[4]
        self.assertEqual(s5["s5_count"], 1)
        self.assertEqual(s5["s5_last_end"], "2026-12-29")
        saved = json.loads((self.state_dir / "S1.json").read_text())
        self.assertEqual(saved["symbol"], s1["symbol"])
        self.assertEqual(saved["themes"], [s1["theme"]])

    def test_prefill_themes_do_not_strand_s1_but_fill_does(self):
        states = self.make_states(
            S1={}, S2={"phase": "HALT"}, S3={"phase": "HALT"},
            S4={"phase": "HALT"}, S5={"phase": "HALT"},
        )
        s1 = states[0]
        s1["themes"] = ["iran"]
        rows = [make_row("iran", "0.88"), make_row("huang", "0.885")]
        changed = fleet.assign(states, rows, dt(28, 0), valid_instrument)
        self.assertEqual([st["slot"] for st in changed], ["S1"])
        self.assertEqual(s1["theme"], "huang")
        self.assertEqual(s1["themes"], ["iran", "huang"])
        self.assertFalse(s1["base_filled"])
        s1.update(phase="FREE", theme="", symbol="", token="", slug="",
                  end="", band=None, base_filled=True, themes=["iran"])
        changed = fleet.assign(states, rows, dt(28, 0), valid_instrument)
        self.assertEqual(changed, [])
        self.assertEqual(s1["phase"], "FREE")

    def test_cooldown_blocks_same_day_entry_then_allows_next_day(self):
        states = self.make_states(
            S1={"phase": "HALT"}, S2={"phase": "FREE"},
            S3={"phase": "HALT"}, S4={"phase": "HALT"},
            S5={"phase": "HALT"},
        )
        s2 = states[1]
        s2["cooldown_date"] = "2026-12-28"
        rows = [make_row("huang", "0.70", end=dt(30, 12))]
        self.assertEqual(
            fleet.assign(states, rows, dt(28, 0), valid_instrument), []
        )
        self.assertEqual(s2["phase"], "FREE")
        changed = fleet.assign(states, rows, dt(29, 0), valid_instrument)
        self.assertEqual(changed, [s2])
        self.assertEqual(s2["phase"], "BUY")
        self.assertEqual(s2["band"], ["0.30", "0.76"])

    def test_s5_second_contract_ends_on_later_date_and_caps_at_two(self):
        states = self.make_states(
            S1={"phase": "HOLD", "themes": ["iran"]},
            S2={"phase": "HOLD", "themes": ["cuba"]},
            S3={"phase": "HOLD", "themes": ["huang"]},
            S4={"phase": "HALT"},
        )
        s5 = states[4]
        first = make_row("chip", "0.70", end=dt(29, 20))
        changed = fleet.assign(states, [first], dt(28, 12),
                               valid_instrument)
        self.assertEqual(changed, [s5])
        self.assertEqual(s5["phase"], "BUY")
        self.assertEqual(s5["s5_count"], 1)
        self.assertEqual(s5["s5_last_end"], "2026-12-29")
        self.assertEqual(s5["band"], ["0.30", "0.76"])
        self.assertEqual(s5["themes"], ["chip"])
        self._clear(s5)
        same_date = make_row("btc", "0.68", end=dt(29, 21))
        later = make_row("btc", "0.68", end=dt(30, 10))
        changed = fleet.assign(states, [same_date, later], dt(29, 0),
                               valid_instrument)
        self.assertEqual(changed, [s5])
        self.assertEqual(s5["symbol"], later.symbol)
        self.assertEqual(s5["theme"], "btc")
        self.assertEqual(s5["end"], "2026-12-30T10:00:00Z")
        self.assertEqual(s5["s5_count"], 2)
        self.assertEqual(s5["s5_last_end"], "2026-12-30")
        self._clear(s5)
        third = make_row("iran", "0.70", end=dt(30, 12))
        changed = fleet.assign(states, [third], dt(29, 12),
                               valid_instrument)
        self.assertEqual(changed, [])
        self.assertEqual(s5["phase"], "FREE")

    def _clear(self, st):
        for name in ("symbol", "token", "slug", "theme", "end", "inc", "c0",
                     "paused_since", "wait_until", "hard_cap", "note",
                     "game_start", "last_hold_poll"):
            st[name] = ""
        st.update(phase="FREE", band=None, pending=None, order_id="",
                  rejects=0, gone=0, base_filled=False, sell_reason=None)

    def test_s5_stays_free_when_nothing_fits(self):
        states = self.held_states()
        rows = [make_row("btc", "0.70", end=dt(31, 12))]
        changed = fleet.assign(states, rows, dt(28, 0), valid_instrument)
        self.assertEqual(changed, [])
        s5 = states[4]
        self.assertEqual(s5["phase"], "FREE")
        self.assertEqual(s5["s5_count"], 0)
        self.assertEqual(s5["s5_last_end"], "")
        self.assertEqual(s5["themes"], [])

    def test_no_assignment_at_or_after_base_entry_end(self):
        states = self.make_states()
        rows = [make_row("iran", "0.88", end=dt(1, 0, month=1, year=2027))]
        self.assertEqual(
            fleet.assign(states, rows, BASE_ENTRY_END, valid_instrument), []
        )
        for st in states:
            self.assertEqual(st["phase"], "FREE")
        before = BASE_ENTRY_END - timedelta(seconds=1)
        changed = fleet.assign(states, rows, before, valid_instrument)
        self.assertEqual([st["slot"] for st in changed], ["S1"])

    def test_invalid_instrument_repicks_without_mutating_rows(self):
        states = self.make_states(
            S1={}, S2={"phase": "HALT"}, S3={"phase": "HALT"},
            S4={"phase": "HALT"}, S5={"phase": "HALT"},
        )
        bad = make_row("iran", "0.88", symbol="A-BAD.POLYMARKET")
        closed = make_row("cuba", "0.885", symbol="B-CLOSED.POLYMARKET")
        good = make_row("huang", "0.886", symbol="C-GOOD.POLYMARKET")
        rows = [bad, closed, good]
        original = list(rows)
        seen = []

        def instrument(symbol):
            seen.append(symbol)
            if symbol == bad.symbol:
                return {"tradable": False, "resolution_status": "open",
                        "price_increment": "0.001"}
            if symbol == closed.symbol:
                return {"tradable": True, "resolution_status": "resolved",
                        "price_increment": "0.001"}
            return valid_instrument(symbol)

        changed = fleet.assign(states, rows, dt(28, 0), instrument)
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["symbol"], good.symbol)
        self.assertEqual(seen, [bad.symbol, closed.symbol, good.symbol])
        self.assertEqual(rows, original)
        self.assertEqual(len(rows), 3)

    def test_refused_instrument_skips_row_and_down_propagates(self):
        states = self.make_states(
            S1={}, S2={"phase": "HALT"}, S3={"phase": "HALT"},
            S4={"phase": "HALT"}, S5={"phase": "HALT"},
        )
        first = make_row("iran", "0.88", symbol="A-REFUSED.POLYMARKET")
        second = make_row("cuba", "0.885", symbol="B-GOOD.POLYMARKET")
        rows = [first, second]

        def refused(symbol):
            if symbol == first.symbol:
                raise Refused(404, "not_found", "gone", {})
            return valid_instrument(symbol)

        changed = fleet.assign(states, rows, dt(28, 0), refused)
        self.assertEqual([st["symbol"] for st in changed], [second.symbol])
        states = self.make_states(
            S1={}, S2={"phase": "HALT"}, S3={"phase": "HALT"},
            S4={"phase": "HALT"}, S5={"phase": "HALT"},
        )

        def down(symbol):
            raise Down("offline")

        with self.assertRaises(Down):
            fleet.assign(states, rows, dt(28, 0), down)
        self.assertEqual(states[0]["phase"], "FREE")


class ProjectedLeaderTests(unittest.TestCase):
    def test_projected_scores_splits_sorted_and_ignores_mppm(self):
        splits = [
            {"day": "2026-12-27", "return": "0.04423504",
             "rf": str(RF_DAY)},
            {"day": "2026-12-26", "return": "0", "rf": str(RF_FIRST)},
        ]
        window = {"splits": splits,
                  "summary": {"mppm_gamma10": "25.73"}}
        got = fleet.projected(window)
        expected = score.score([0.0, 0.04423504], [RF_FIRST, RF_DAY])
        self.assertAlmostEqual(got, expected, places=9)
        self.assertAlmostEqual(got, 1.651, places=3)
        self.assertNotAlmostEqual(got, 25.73, places=1)

    def test_projected_pads_missing_days(self):
        window = {"splits": [
            {"day": "2026-12-26", "return": "0.0",
             "rf": str(RF_FIRST)},
            {"day": "2026-12-27", "return": "0.04423504",
             "rf": str(RF_DAY)},
        ]}
        expected = score.score([0.0, 0.04423504], [RF_FIRST, RF_DAY])
        self.assertAlmostEqual(fleet.projected(window), expected, places=9)
        empty = fleet.projected({"splits": []})
        self.assertAlmostEqual(empty, score.score([], []), places=9)

    def test_leader_tie_goes_to_lower_slot_name(self):
        self.assertEqual(fleet.leader({"S1": 1.0, "S2": 2.0, "S3": 2.0}),
                         "S2")
        self.assertEqual(fleet.leader({"S5": 3.0, "S4": 3.0}), "S4")
        self.assertEqual(fleet.leader({"S9": 1.0, "S1": 1.0}), "S1")
        with self.assertRaises(ValueError):
            fleet.leader({})


if __name__ == "__main__":
    unittest.main()
