"""Offline tests for the slot engine and state safety rules."""

import fcntl
import json
import os
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from bot import engine, state
from bot.const import (
    ALL_STOP, FILL_WAIT_S, HOLD_POLL_S, PAUSE_MAX_S, REJECT_MAX,
    REJECT_WAIT_S,
)
from bot.venue import Refused
from tests.fake_venue import Crash, FakeVenue


def fail_submit(exc, times=1):
    left = [times]

    def hook(method, stage):
        if method == "submit" and stage == "before" and left[0] != 0:
            if left[0] > 0:
                left[0] -= 1
            raise exc

    return hook


class EngineTests(unittest.TestCase):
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
        self.slot = "S1"
        self.sym = "US_TEST.POLYMARKET"
        self.commit = "abc12345"
        self.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
        self.slept = []
        self.sleep = self.slept.append

    def iso(self, moment):
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def state(self, **over):
        st = state.defaults(self.slot)
        st.update(
            commit8=self.commit, phase="BUY", symbol=self.sym,
            token="tok", slug="us-test", theme="test",
            end="2026-12-31T00:00:00Z", inc="0.001",
            band=["0.80", "0.96"],
        )
        st.update(over)
        return st

    def step(self, st, venue, now=None, book=True, save=None):
        moment = self.now if now is None else now
        levels = venue.book() if book is True else book
        saver = save or (lambda: state.save(st["slot"], st))
        engine.step(st, venue, levels, moment, self.sleep, saver)

    def saver(self, st, snaps=None):
        snaps = [] if snaps is None else snaps

        def save():
            snaps.append(deepcopy(st))
            state.save(st["slot"], st)

        return save, snaps

    def order_body(self, cid="mf1.abc12345.1", **over):
        body = {
            "client_order_id": cid, "symbol": self.sym,
            "asset_class": "prediction", "side": "buy", "type": "limit",
            "qty": "10", "limit_price": "0.895",
            "time_in_force": "gtc",
        }
        body.update(over)
        return body

    def log_records(self):
        records = []
        folder = Path(self.tmp.name)
        for path in sorted(folder.glob("log-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                records.append(json.loads(line))
        return records

    def test_normal_buy_reaches_hold_with_ten_fills(self):
        st = self.state()
        venue = FakeVenue()
        for tick in range(80):
            self.step(st, venue, self.now + timedelta(seconds=15 * tick))
            if st["phase"] == "HOLD":
                break
        self.assertEqual(st["phase"], "HOLD")
        self.assertGreaterEqual(len(venue.fills), 10)
        self.assertGreaterEqual(len(venue.orders), 10)
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        for order in venue.orders.values():
            self.assertTrue(order["client_order_id"].startswith(
                f"mf1.{self.commit}."))
            self.assertEqual(order["status"], "filled")
            self.assertIsInstance(order["qty"], str)
            self.assertIsInstance(order["limit_price"], str)

    def test_crash_after_save_before_send(self):
        venue = FakeVenue()
        venue.crash_before_submit = 1
        st = self.state()
        with self.assertRaises(Crash):
            self.step(st, venue)
        saved = state.load("S1")
        self.assertIsNotNone(saved["pending"])
        self.assertEqual(saved["order_id"], "")
        self.assertEqual(saved["n"], 1)
        self.assertEqual(len(venue.orders), 0)
        self.assertEqual(len(venue.submitted_bodies), 0)
        self.step(saved, venue)
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(len(venue.submitted_bodies), 1)
        self.assertIsNone(saved["pending"])
        self.assertEqual(saved["order_id"], "")
        self.assertEqual(saved["phase"], "BUY")

    def test_crash_after_send_before_answer_makes_one_order(self):
        venue = FakeVenue()
        venue.crash_after_accept = 1
        st = self.state()
        with self.assertRaises(Crash):
            self.step(st, venue)
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(len(venue.fills), 1)
        saved = state.load("S1")
        self.assertIsNotNone(saved["pending"])
        self.assertEqual(saved["order_id"], "")
        self.step(saved, venue)
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(len(venue.fills), 1)
        self.assertEqual(len(venue.submitted_bodies), 2)
        self.assertEqual(venue.submitted_bodies[0],
                         venue.submitted_bodies[1])
        self.assertIsNone(saved["pending"])
        self.assertEqual(saved["order_id"], "")
        self.assertEqual(saved["n"], 1)

    def test_partial_fill_then_cancel(self):
        venue = FakeVenue(levels=[("0", "100"), ("0.012", "1000000")])
        st = self.state()
        self.step(st, venue)
        self.assertEqual(len(venue.orders), 1)
        order = next(iter(venue.orders.values()))
        self.assertEqual(order["status"], "cancelled")
        self.assertEqual(Decimal(order["filled_qty"]), Decimal("100"))
        self.assertEqual(Decimal(venue.positions_data[self.sym]["qty"]), 100)
        self.assertEqual(venue.cash, Decimal("99911.5"))
        self.assertIn("cancel", venue.calls)
        self.assertEqual(self.slept, [FILL_WAIT_S, 1])
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        self.assertEqual(st["phase"], "BUY")

    def test_volume_cap_hard_cap(self):
        exc = Refused(422, "order_refused", "volume_cap",
                      {"max_qty": "1000"})
        venue = FakeVenue(hook=fail_submit(exc, 1))
        st = self.state()
        self.step(st, venue)
        self.assertEqual(Decimal(st["hard_cap"]), Decimal("980"))
        self.assertEqual(st["wait_until"],
                         self.iso(self.now + timedelta(seconds=REJECT_WAIT_S)))
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        self.assertEqual(st["phase"], "BUY")
        self.assertEqual(len(venue.orders), 0)
        self.step(st, venue, self.now + timedelta(seconds=REJECT_WAIT_S - 1))
        self.assertEqual(len(venue.orders), 0)
        self.step(st, venue, self.now + timedelta(seconds=REJECT_WAIT_S))
        self.assertEqual(len(venue.orders), 1)
        body = venue.submitted_bodies[-1]
        self.assertEqual(body["qty"], "980.00")
        self.assertEqual(Decimal(body["qty"]), Decimal("980"))
        self.assertEqual(st["hard_cap"], "")

    def test_market_disputed_goes_to_hold(self):
        exc = Refused(422, "order_refused", "market_disputed", {})
        venue = FakeVenue(hook=fail_submit(exc, 1))
        st = self.state()
        self.step(st, venue)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["wait_until"],
                         self.iso(self.now + timedelta(seconds=HOLD_POLL_S)))
        self.assertEqual(st["gone"], 0)
        self.assertIsNone(st["pending"])
        self.assertEqual(len(venue.orders), 0)
        before = len(venue.calls)
        self.step(st, venue)
        self.assertEqual(len(venue.calls), before)

    def test_five_other_refusals_go_to_hold(self):
        exc = Refused(422, "order_refused", "price_band", {})
        venue = FakeVenue(hook=fail_submit(exc, -1))
        st = self.state()
        for i in range(REJECT_MAX):
            now = self.now + timedelta(seconds=REJECT_WAIT_S * i)
            self.step(st, venue, now)
            if i < REJECT_MAX - 1:
                self.assertEqual(st["phase"], "BUY")
                self.assertEqual(st["rejects"], i + 1)
                self.assertIsNone(st["pending"])
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["rejects"], REJECT_MAX)
        self.assertEqual(st["gone"], 0)
        wait = (self.now + timedelta(
            seconds=REJECT_WAIT_S * (REJECT_MAX - 1) + HOLD_POLL_S))
        self.assertEqual(st["wait_until"], self.iso(wait))
        self.assertEqual(st["n"], REJECT_MAX)
        self.assertEqual(len(venue.orders), 0)

    def test_cost_jump_pauses_then_holds_after_hour(self):
        venue = FakeVenue()
        st = self.state(c0="0.80")
        self.step(st, venue)
        self.assertEqual(st["phase"], "BUY")
        self.assertEqual(st["paused_since"], self.iso(self.now))
        self.assertEqual(len(venue.orders), 0)
        self.step(st, venue, self.now + timedelta(seconds=PAUSE_MAX_S - 1))
        self.assertEqual(st["phase"], "BUY")
        self.assertEqual(len(venue.orders), 0)
        later = self.now + timedelta(seconds=PAUSE_MAX_S)
        self.step(st, venue, later)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["wait_until"],
                         self.iso(later + timedelta(seconds=HOLD_POLL_S)))
        self.assertEqual(st["gone"], 0)
        self.assertIsNone(st["pending"])

    def test_band_top_cost_pauses(self):
        venue = FakeVenue(ask="0.90", bid="0.895")
        st = self.state(c0="0.90", band=["0.80", "0.90"])
        self.step(st, venue)
        self.assertEqual(st["phase"], "BUY")
        self.assertEqual(st["paused_since"], self.iso(self.now))
        self.assertEqual(len(venue.orders), 0)

    def test_news_drop_goes_to_hold(self):
        venue = FakeVenue()
        st = self.state(c0="0.98")
        self.step(st, venue)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["note"], "news")
        self.assertEqual(st["wait_until"],
                         self.iso(self.now + timedelta(seconds=HOLD_POLL_S)))
        self.assertEqual(st["gone"], 0)
        self.assertEqual(len(venue.orders), 0)

    def test_cash_below_left_min_sends_nothing(self):
        venue = FakeVenue(cash="299")
        st = self.state()
        self.step(st, venue)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["wait_until"],
                         self.iso(self.now + timedelta(seconds=HOLD_POLL_S)))
        self.assertEqual(st["gone"], 0)
        self.assertEqual(len(venue.orders), 0)
        self.assertEqual(venue.submit_count, 0)
        self.assertEqual(st["n"], 0)

    def test_stop_files_send_nothing_and_cancel_order(self):
        folder = Path(self.tmp.name)
        body = self.order_body()
        venue = FakeVenue()
        seed = venue.seed_order(body, status="accepted")
        st = self.state(n=1, pending=body, order_id=seed["id"])
        save, snaps = self.saver(st)
        (folder / "STOP").write_text("", encoding="utf-8")
        self.step(st, venue, save=save)
        self.assertEqual(venue.orders[seed["id"]]["status"], "cancelled")
        self.assertEqual(len(venue.submitted_bodies), 0)
        self.assertEqual(snaps, [])
        self.assertEqual(st["pending"], body)
        self.assertEqual(st["order_id"], seed["id"])
        (folder / "STOP").unlink()
        (folder / "STOP_S1").write_text("", encoding="utf-8")
        venue2 = FakeVenue()
        st2 = self.state()
        save2, snaps2 = self.saver(st2)
        self.step(st2, venue2, save=save2)
        self.assertEqual(venue2.calls, [])
        self.assertEqual(snaps2, [])
        (folder / "STOP_S1").unlink()

    def test_hold_polls_and_early_settlement_frees(self):
        venue = FakeVenue(position={"symbol": self.sym, "qty": "10"})
        st = self.state(
            phase="HOLD", c0="0.90", paused_since="2026-12-28T11:00:00Z",
            band=["0.80", "0.96"], rejects=2, hard_cap="5", note="old",
            themes=["test", "other"], n=7, s5_count=1,
            s5_last_end="2026-12-31T00:00:00Z", roll_used=True,
        )
        self.step(st, venue)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["gone"], 0)
        self.assertEqual(venue.calls.count("positions"), 1)
        self.assertEqual(st["wait_until"],
                         self.iso(self.now + timedelta(seconds=HOLD_POLL_S)))
        self.step(st, venue, self.now + timedelta(seconds=HOLD_POLL_S - 1))
        self.assertEqual(venue.calls.count("positions"), 1)
        venue.positions_data.clear()
        due = self.now + timedelta(seconds=HOLD_POLL_S)
        self.step(st, venue, due)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["gone"], 1)
        self.assertEqual(st["wait_until"],
                         self.iso(due + timedelta(seconds=HOLD_POLL_S)))
        self.step(st, venue, due + timedelta(seconds=HOLD_POLL_S - 1))
        self.assertEqual(venue.calls.count("positions"), 2)
        done = due + timedelta(seconds=HOLD_POLL_S)
        self.step(st, venue, done)
        self.assertEqual(st["phase"], "FREE")
        for name in ("symbol", "token", "slug", "theme", "end", "inc", "c0",
                     "paused_since", "wait_until", "hard_cap", "note"):
            self.assertEqual(st[name], "")
        self.assertIsNone(st["band"])
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        self.assertEqual(st["rejects"], 0)
        self.assertEqual(st["gone"], 0)
        self.assertEqual(st["n"], 7)
        self.assertEqual(st["commit8"], self.commit)
        self.assertEqual(st["themes"], ["test", "other"])
        self.assertEqual(st["s5_count"], 1)
        self.assertEqual(st["s5_last_end"], "2026-12-31T00:00:00Z")
        self.assertTrue(st["roll_used"])
        self.assertEqual(state.load("S1")["phase"], "FREE")

    def test_state_roundtrip_and_corrupt_file_renamed(self):
        folder = Path(self.tmp.name)
        self.assertEqual(state.load("S1"), state.defaults("S1"))
        data = state.load("S2")
        data.update(n=3, themes=["cuba"], c0=Decimal("0.89"),
                    end=datetime(2026, 12, 31, tzinfo=timezone.utc))
        state.save("S2", data)
        self.assertFalse((folder / "S2.json.tmp").exists())
        loaded = state.load("S2")
        self.assertEqual(loaded["n"], 3)
        self.assertEqual(loaded["themes"], ["cuba"])
        self.assertEqual(loaded["c0"], "0.89")
        self.assertEqual(loaded["end"], "2026-12-31T00:00:00Z")
        state.save("S3", {"n": 4})
        partial = state.load("S3")
        self.assertEqual(partial, {**state.defaults("S3"), "n": 4})
        (folder / "S4.json").write_text("{bad", encoding="utf-8")
        self.assertEqual(state.load("S4"), state.defaults("S4"))
        self.assertTrue((folder / "S4.bad").exists())
        self.assertFalse((folder / "S4.json").exists())
        (folder / "S5.json").write_text("[]", encoding="utf-8")
        self.assertEqual(state.load("S5"), state.defaults("S5"))
        self.assertTrue((folder / "S5.bad").exists())

    def test_all_stop_sends_nothing(self):
        venue = FakeVenue()
        st = self.state()
        save, snaps = self.saver(st)
        self.step(st, venue, now=ALL_STOP, save=save)
        self.assertEqual(venue.calls, [])
        self.assertEqual(snaps, [])
        self.assertEqual(st["phase"], "BUY")
        body = self.order_body()
        st2 = self.state(n=1, pending=body)
        save2, snaps2 = self.saver(st2)
        self.step(st2, venue, now=ALL_STOP + timedelta(seconds=1),
                  save=save2)
        self.assertEqual(venue.calls, [])
        self.assertIsNone(st2["pending"])
        self.assertEqual(st2["order_id"], "")
        self.assertEqual(len(snaps2), 1)
        self.assertEqual(venue.submit_count, 0)

    def test_qty_below_min_skips_and_clears_hard_cap(self):
        venue = FakeVenue()
        st = self.state(hard_cap="0.005")
        save, snaps = self.saver(st)
        self.step(st, venue, save=save)
        self.assertEqual(st["hard_cap"], "")
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        self.assertEqual(st["n"], 0)
        self.assertEqual(venue.submit_count, 0)
        self.assertEqual(len(venue.orders), 0)
        self.assertEqual(state.load("S1")["hard_cap"], "")
        self.assertIn("skip_qty",
                      [rec["event"] for rec in self.log_records()])
        self.assertGreaterEqual(len(snaps), 2)
        venue2 = FakeVenue()
        venue2.set_instrument(self.sym, min_qty="5000")
        st2 = self.state()
        self.step(st2, venue2)
        self.assertEqual(len(venue2.orders), 0)
        self.assertEqual(st2["n"], 0)

    def test_buy_guard_blocks_bad_instrument_and_oversize(self):
        venue = FakeVenue()
        venue.set_instrument(self.sym, asset_class="crypto")
        st = self.state()
        self.step(st, venue)
        self.assertEqual(venue.submit_count, 0)
        self.assertIsNone(st["pending"])
        self.assertEqual(st["n"], 0)
        venue2 = FakeVenue(cash="1000")
        st2 = self.state(symbol="BTC-USD")
        self.step(st2, venue2)
        self.assertEqual(venue2.submit_count, 0)
        self.assertEqual(st2["n"], 0)
        venue3 = FakeVenue(cash="1000")
        st3 = self.state()
        self.step(st3, venue3)
        self.assertEqual(venue3.submit_count, 0)
        self.assertEqual(st3["n"], 0)
        guards = [rec for rec in self.log_records()
                  if rec["event"] == "guard"]
        self.assertEqual(len(guards), 3)

    def test_sell_limit_rounds_by_price_increment(self):
        cases = [
            ("0.986", "0.001", "0.983"),
            ("0.986", "0.01", "0.98"),
            ("0.985", "0.001", "0.982"),
            ("0.999", "0.01", "0.99"),
        ]
        for bid, inc, expected in cases:
            with self.subTest(bid=bid, inc=inc):
                ask = str(Decimal(bid) + Decimal("0.0005"))
                venue = FakeVenue(bid=bid, ask=ask, position={
                    "symbol": self.sym, "qty": "100"})
                st = self.state(phase="SELL", inc=inc)
                self.step(st, venue)
                body = venue.submitted_bodies[-1]
                self.assertEqual(body["side"], "sell")
                self.assertEqual(body["qty"], "100")
                self.assertEqual(Decimal(body["limit_price"]),
                                 Decimal(expected))
                self.assertEqual(len(venue.orders), 1)
                order = next(iter(venue.orders.values()))
                self.assertEqual(order["status"], "filled")

    def test_auth_errors_halt_and_log(self):
        for status in (401, 403):
            with self.subTest(status=status):
                exc = Refused(status, "unauthorized", "bad key", {})
                venue = FakeVenue(hook=fail_submit(exc, -1))
                st = self.state(c0="0.89")
                save, snaps = self.saver(st)
                self.step(st, venue, save=save)
                self.assertEqual(st["phase"], "HALT")
                self.assertEqual(st["note"], "AUTH")
                self.assertIsNone(st["pending"])
                self.assertEqual(st["order_id"], "")
                self.assertEqual(len(snaps), 2)
                after = list(venue.calls)
                self.step(st, venue, save=save)
                self.assertEqual(venue.calls, after)
                self.assertEqual(len(snaps), 2)
        auth = [rec for rec in self.log_records()
                if rec["event"] == "AUTH"]
        self.assertEqual(len(auth), 2)
        self.assertEqual({rec["status"] for rec in auth}, {401, 403})

    def test_conflict_adopts_existing_order(self):
        venue = FakeVenue()
        cid = f"mf1.{self.commit}.1"
        seed = venue.seed_order(self.order_body(cid), status="accepted")
        exc = Refused(409, "idempotency_conflict", "duplicate", {})
        venue.hook = fail_submit(exc, 1)
        st = self.state()
        save, snaps = self.saver(st)
        self.step(st, venue, save=save)
        self.assertEqual(st["n"], 1)
        self.assertEqual(st["order_id"], seed["id"])
        self.assertEqual(st["pending"]["client_order_id"], cid)
        self.assertEqual(st["phase"], "BUY")
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(st["rejects"], 0)
        self.step(st, venue, save=save)
        self.assertIsNone(st["pending"])
        self.assertEqual(st["order_id"], "")
        self.assertEqual(venue.orders[seed["id"]]["status"], "cancelled")
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(st["n"], 1)
        self.step(st, venue, save=save)
        cid2 = f"mf1.{self.commit}.2"
        self.assertEqual(st["n"], 2)
        self.assertIn(cid2, venue.by_cid)
        self.assertEqual(venue.by_cid[cid2]["order"]["status"], "filled")

    def test_lock_exits_3_when_held(self):
        handle = state.lock()
        try:
            with self.assertRaises(SystemExit) as caught:
                state.lock()
            self.assertEqual(caught.exception.code, 3)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        again = state.lock()
        try:
            self.assertTrue(again)
        finally:
            fcntl.flock(again, fcntl.LOCK_UN)
            again.close()

    def test_log_jsonl_drops_secrets(self):
        state.log("S1", "probe", n=3, theme="cuba", key="SECRET-KEY",
                  api_key="x", token="tok-secret", password="pw",
                  authorization="Bearer z", secret="s")
        paths = list(Path(self.tmp.name).glob("log-*.jsonl"))
        self.assertEqual(len(paths), 1)
        raw = paths[0].read_text(encoding="utf-8")
        lines = raw.splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(set(record),
                         {"time", "slot", "event", "n", "theme"})
        self.assertEqual(record["slot"], "S1")
        self.assertEqual(record["event"], "probe")
        self.assertEqual(record["n"], 3)
        self.assertEqual(record["theme"], "cuba")
        self.assertRegex(record["time"],
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertNotIn("SECRET-KEY", raw)
        self.assertNotIn("tok-secret", raw)
        self.assertNotIn("Bearer", raw)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        self.assertEqual(paths[0].name, f"log-{stamp}.jsonl")

    def test_sell_last_piece_exact_quantity_and_cap(self):
        venue = FakeVenue(bid="0.986", ask="0.987", position={
            "symbol": self.sym, "qty": "1234.5600"})
        st = self.state(phase="SELL", themes=["test", "other"])
        self.step(st, venue)
        body = venue.submitted_bodies[-1]
        self.assertEqual(body["qty"], "1234.5600")
        self.assertEqual(body["limit_price"], "0.983")
        self.assertEqual(venue.positions(), [])
        self.step(st, venue)
        self.assertEqual(st["phase"], "FREE")
        self.assertEqual(st["symbol"], "")
        self.assertEqual(st["themes"], ["test", "other"])
        venue2 = FakeVenue(bid="0.986", ask="0.987", position={
            "symbol": self.sym, "qty": "6000.5"})
        st2 = self.state(phase="SELL")
        self.step(st2, venue2)
        self.assertEqual(venue2.submitted_bodies[-1]["qty"], "5000")
        self.assertEqual(venue2.positions()[0]["qty"], "1000.5")
        self.step(st2, venue2)
        self.assertEqual(venue2.submitted_bodies[-1]["qty"], "1000.5")
        self.assertEqual(venue2.positions(), [])
        self.step(st2, venue2)
        self.assertEqual(st2["phase"], "FREE")

    def test_sell_skips_below_min_bid(self):
        venue = FakeVenue(bid="0.98", ask="0.985", position={
            "symbol": self.sym, "qty": "10"})
        st = self.state(phase="SELL")
        self.step(st, venue)
        self.assertEqual(st["phase"], "SELL")
        self.assertEqual(venue.calls, [])
        self.assertEqual(len(venue.orders), 0)
        self.assertEqual(venue.positions_data[self.sym]["qty"], "10")

    def test_fake_venue_guards_and_replay(self):
        venue = FakeVenue()
        good = self.order_body(cid="mf1.abc12345.1", qty="100")
        first = venue.submit(good)
        replay = venue.submit(deepcopy(good))
        self.assertEqual(replay["order"]["id"], first["order"]["id"])
        self.assertEqual(len(venue.orders), 1)
        self.assertEqual(len(venue.fills), 1)
        with self.assertRaises(AssertionError):
            venue.submit(self.order_body(cid="mf1.abc12345.1", qty="101"))
        with self.assertRaises(AssertionError):
            venue.submit(self.order_body(
                cid="mf1.abc12345.2", asset_class="crypto"))
        poor = FakeVenue(cash="10")
        with self.assertRaises(AssertionError):
            poor.submit(self.order_body(cid="mf1.abc12345.1", qty="20"))
        rich = FakeVenue()
        with self.assertRaises(AssertionError):
            rich.submit(self.order_body(cid="mf1.abc12345.1", qty="30000"))

    def test_recover_aligns_n_and_adopts_position(self):
        venue = FakeVenue(position=[
            {"symbol": self.sym, "qty": "5", "asset_class": "prediction"},
            {"symbol": "BTC-USD", "qty": "1", "asset_class": "crypto"},
        ])
        venue.seed_order(self.order_body(cid=f"mf1.{self.commit}.4"))
        end = datetime(2027, 1, 2, 12, tzinfo=timezone.utc)
        row = SimpleNamespace(symbol=self.sym, token="tok-r", slug="us-r",
                              theme="cuba", end=end)
        st = self.state(phase="FREE", n=2, token="", slug="", theme="",
                        end="", themes=["old"], band=None, c0="")
        engine.recover(st, venue, [row])
        self.assertEqual(st["n"], 4)
        self.assertEqual(st["phase"], "HOLD")
        self.assertEqual(st["symbol"], self.sym)
        self.assertEqual(st["token"], "tok-r")
        self.assertEqual(st["slug"], "us-r")
        self.assertEqual(st["theme"], "cuba")
        self.assertEqual(st["end"], "2027-01-02T12:00:00Z")
        self.assertEqual(st["themes"], ["old", "cuba"])
        self.assertEqual(st["gone"], 0)
        pending = self.order_body(cid="keep-me")
        st2 = self.state(phase="BUY", pending=pending)
        engine.recover(st2, venue, [row])
        self.assertEqual(st2["n"], 4)
        self.assertIs(st2["pending"], pending)
        st3 = self.state(phase="FREE", n=0, themes=[], symbol="",
                         token="", slug="", theme="", end="")
        engine.recover(st3, venue, [])
        self.assertEqual(st3["phase"], "HOLD")
        self.assertEqual(st3["symbol"], self.sym)
        self.assertEqual(st3["themes"], [])
        self.assertEqual(st3["token"], "")
