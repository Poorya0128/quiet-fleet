"""Offline tests for the final roll and persisted locked leader."""

import unittest
from datetime import timedelta
from decimal import Decimal

from bot import fleet, state
from bot.const import ROLL_BUY_END, ROLL_FROM
from tests.test_fleet import FleetBase, dt, make_row, valid_instrument

ROLL_NOW = dt(1, 6, month=1, year=2027)
ROLL_END = "2027-01-02T10:00:00Z"


def roll_row(key, ask="0.68", end=None):
    end = dt(2, 10, month=1, year=2027) if end is None else end
    return make_row(key, ask, end=end)


class RollTests(FleetBase):
    def _roll_states(self):
        return self.make_states(S5={"phase": "HALT"})

    def _all_equities(self, amount=Decimal("100000")):
        return {slot: amount for slot in fleet.SLOTS}

    def _log_records(self):
        records = []
        for path in sorted(self.state_dir.glob("log-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                import json
                records.append(json.loads(line))
        return records

    def test_leader_never_rolls_and_locked_leader_persists(self):
        states = self._roll_states()
        scores = {"S1": 2.0, "S2": 1.0, "S3": 0.5, "S4": 0.2}
        rows = [roll_row("iran", "0.68"), roll_row("huang", "0.72")]
        changed = fleet.roll(
            states, scores, self._all_equities(), {}, rows, ROLL_NOW,
            valid_instrument, None,
        )
        s1 = states[0]
        self.assertEqual(s1["phase"], "FREE")
        self.assertEqual(s1["symbol"], "")
        self.assertFalse(s1["roll_used"])
        self.assertEqual([st["slot"] for st in changed], ["S2", "S3"])
        for st in changed:
            self.assertEqual(st["phase"], "BUY")
            self.assertTrue(st["roll_used"])
            self.assertEqual(st["band"], ["0.55", "0.85"])
        self.assertEqual({states[1]["theme"], states[2]["theme"]},
                         {"iran", "huang"})
        self.assertNotEqual(states[1]["symbol"], states[2]["symbol"])
        self.assertEqual(state.load_leader(), "S1")
        again = fleet.roll(
            states, {"S1": -5.0, "S4": 99.0}, self._all_equities(), {},
            [], ROLL_NOW, valid_instrument, None,
        )
        self.assertEqual(again, [])
        self.assertEqual(state.load_leader(), "S1")
        leaders = [rec for rec in self._log_records()
                   if rec["event"] == "leader"]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(leaders[0]["leader"], "S1")

    def test_equity_gate_uses_passed_equities_and_locked_argument(self):
        states = self.make_states(
            S3={"phase": "HALT"}, S4={"phase": "HALT"},
            S5={"phase": "HALT"},
        )
        rows = [roll_row("iran")]
        changed = fleet.roll(
            states, {"S2": 9.0}, {"S2": Decimal("49999")}, {}, rows,
            ROLL_NOW, valid_instrument, "S1",
        )
        self.assertEqual(changed, [])
        self.assertEqual(states[1]["phase"], "FREE")
        self.assertEqual(state.load_leader(), "S1")
        changed = fleet.roll(
            states, {}, {"S2": Decimal("50000")}, {}, rows, ROLL_NOW,
            valid_instrument, None,
        )
        self.assertEqual(changed, [states[1]])
        self.assertEqual(states[1]["phase"], "BUY")
        self.assertTrue(states[1]["roll_used"])
        self.assertEqual(states[1]["band"], ["0.55", "0.85"])

    def test_outside_roll_window_does_nothing(self):
        states = self._roll_states()
        rows = [roll_row("iran")]
        for now in (ROLL_FROM - timedelta(seconds=1), ROLL_BUY_END):
            changed = fleet.roll(
                states, {"S1": 2.0, "S2": 1.0}, self._all_equities(), {},
                rows, now, valid_instrument, None,
            )
            self.assertEqual(changed, [])
            self.assertEqual(states[1]["phase"], "FREE")
        self.assertIsNone(state.load_leader())

    def test_wait_gate_blocks_mid_bid_then_releases_at_985(self):
        overrides = {
            "S1": {
                "phase": "HOLD", "symbol": "HELD.POLYMARKET",
                "theme": "cuba", "themes": ["cuba"], "end": ROLL_END,
            },
            "S3": {"phase": "HALT"}, "S4": {"phase": "HALT"},
            "S5": {"phase": "HALT"},
        }
        rows = [roll_row("huang")]
        equities = {"S2": Decimal("100000")}
        for bid in (Decimal("0.5"), Decimal("0.984")):
            states = self.make_states(**overrides)
            changed = fleet.roll(
                states, {}, equities, {"HELD.POLYMARKET": bid}, rows,
                ROLL_NOW, valid_instrument, "S1",
            )
            self.assertEqual(changed, [])
            self.assertEqual(states[1]["phase"], "FREE")
            self.assertIsNone(state.load_leader())
        states = self.make_states(**overrides)
        changed = fleet.roll(
            states, {}, equities, {"HELD.POLYMARKET": Decimal("0.985")},
            rows, ROLL_NOW, valid_instrument, "S1",
        )
        self.assertEqual(changed, [states[1]])
        self.assertEqual(states[1]["phase"], "BUY")
        self.assertEqual(state.load_leader(), "S1")

    def test_wait_gate_ready_when_floor_expired_or_deadline(self):
        cases = [
            ("floor", ROLL_NOW, ROLL_END, Decimal("0.015")),
            ("expired", dt(2, 1, month=1, year=2027),
             "2027-01-01T23:00:00Z", None),
            ("deadline", dt(2, 0, month=1, year=2027), ROLL_END, None),
        ]
        for name, now, end, bid in cases:
            with self.subTest(name=name):
                states = self.make_states(
                    S1={
                        "phase": "HOLD", "symbol": "HELD.POLYMARKET",
                        "theme": "cuba", "themes": ["cuba"], "end": end,
                    },
                    S3={"phase": "HALT"}, S4={"phase": "HALT"},
                    S5={"phase": "HALT"},
                )
                bids = {} if bid is None else {"HELD.POLYMARKET": bid}
                changed = fleet.roll(
                    states, {}, {"S2": Decimal("100000")}, bids,
                    [roll_row("huang")], now, valid_instrument, "S1",
                )
                self.assertEqual(changed, [states[1]])
                self.assertEqual(states[1]["phase"], "BUY")

    def test_holding_slot_sells_on_high_bid_then_assigns_once_free(self):
        states = self.make_states(
            S2={
                "phase": "HOLD", "symbol": "HELD.POLYMARKET",
                "theme": "cuba", "themes": ["cuba"], "end": ROLL_END,
            },
            S3={"phase": "HALT"}, S4={"phase": "HALT"},
            S5={"phase": "HALT"},
        )
        rows = [roll_row("huang")]
        equities = {"S2": Decimal("100000")}
        changed = fleet.roll(
            states, {}, equities, {"HELD.POLYMARKET": Decimal("0.99")},
            rows, ROLL_NOW, valid_instrument, "S1",
        )
        s2 = states[1]
        self.assertEqual(changed, [s2])
        self.assertEqual(s2["phase"], "SELL")
        self.assertEqual(s2["sell_reason"], "roll")
        self.assertFalse(s2["roll_used"])
        s2.update(phase="FREE", symbol="", theme="", end="", band=None,
                  sell_reason=None)
        changed = fleet.roll(
            states, {}, equities, {}, rows, ROLL_NOW,
            valid_instrument, None,
        )
        self.assertEqual(changed, [s2])
        self.assertEqual(s2["phase"], "BUY")
        self.assertTrue(s2["roll_used"])
        self.assertEqual(s2["symbol"], "HUANG-YES.POLYMARKET")
        self.assertEqual(s2["theme"], "huang")
        self.assertEqual(s2["themes"], ["cuba", "huang"])

    def test_waiting_slot_at_floor_is_not_sold(self):
        states = self.make_states(
            S2={
                "phase": "HOLD", "symbol": "HELD.POLYMARKET",
                "theme": "cuba", "themes": ["cuba"], "end": ROLL_END,
            },
            S3={"phase": "HALT"}, S4={"phase": "HALT"},
            S5={"phase": "HALT"},
        )
        changed = fleet.roll(
            states, {}, {"S2": Decimal("100000")},
            {"HELD.POLYMARKET": Decimal("0.01")}, [roll_row("huang")],
            ROLL_NOW, valid_instrument, "S1",
        )
        self.assertEqual(changed, [])
        self.assertEqual(states[1]["phase"], "HOLD")
        self.assertFalse(states[1]["roll_used"])
        self.assertEqual(state.load_leader(), "S1")


if __name__ == "__main__":
    unittest.main()
