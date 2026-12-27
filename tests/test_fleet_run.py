"""Offline tests for fleet startup, async scans, run loop and isolation."""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from bot import fleet, rules, state
from bot.const import ALL_STOP, BASE_ENTRY_END, ROLL_FROM, TICK_S
from tests.fake_venue import FakeVenue

UTC = timezone.utc


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class StateDirCase(unittest.TestCase):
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
        self.dir = Path(self.tmp.name)

    def log_records(self):
        records = []
        for path in sorted(self.dir.glob("log-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                records.append(json.loads(line))
        return records


class StartupTests(StateDirCase):
    def test_changed_commit8_exits_four_before_recover(self):
        st = state.defaults("S1")
        st["commit8"] = "saved111"
        state.save("S1", st)
        venues = {slot: object() for slot in fleet.SLOTS}
        commits = {slot: "file2222" for slot in fleet.SLOTS}
        called = []
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                fleet.startup(
                    venues, [], commits,
                    recover=lambda st, venue, rows: called.append(st["slot"]),
                )
        self.assertEqual(caught.exception.code, 4)
        self.assertEqual(called, [])

    def test_matching_commit8_is_saved_and_recover_called(self):
        venues = {slot: object() for slot in fleet.SLOTS}
        commits = {slot: f"c{index}000000" for index, slot in
                   enumerate(fleet.SLOTS, 1)}
        seen = []
        states = fleet.startup(
            venues, [], commits,
            recover=lambda st, venue, rows: seen.append(st["slot"]),
        )
        self.assertEqual(seen, list(fleet.SLOTS))
        for slot in fleet.SLOTS:
            self.assertEqual(states[slot]["commit8"], commits[slot])
            saved = state.load(slot)
            self.assertEqual(saved["commit8"], commits[slot])


class ScanWorkerTests(unittest.TestCase):
    def wait_snap(self, worker, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snap = worker.take()
            if snap is not None:
                return snap
            time.sleep(0.005)
        self.fail("scan snapshot did not arrive")

    def test_request_while_busy_is_rejected_and_snapshot_is_atomic(self):
        gate = threading.Event()
        started = threading.Event()
        calls = []

        def scan(now):
            calls.append(now)
            started.set()
            gate.wait(5)
            return ["row-a", "row-b"]

        worker = fleet.ScanWorker(scan)
        self.addCleanup(worker.close)
        now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
        self.assertTrue(worker.request(now))
        self.assertTrue(started.wait(5))
        self.assertTrue(worker.busy())
        self.assertFalse(worker.request(now + timedelta(seconds=1)))
        self.assertIsNone(worker.take())
        gate.set()
        snap = self.wait_snap(worker)
        self.assertEqual(snap, (["row-a", "row-b"], None))
        self.assertEqual(calls, [now])
        deadline = time.monotonic() + 5
        while worker.busy() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(worker.busy())

    def test_scan_error_is_returned_to_the_loop(self):
        def scan(now):
            raise ValueError("bad scan")

        worker = fleet.ScanWorker(scan)
        self.addCleanup(worker.close)
        now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
        self.assertTrue(worker.request(now))
        rows, error = self.wait_snap(worker)
        self.assertIsNone(rows)
        self.assertIsInstance(error, ValueError)


class RunLoopTests(StateDirCase):
    def test_loop_keeps_ticking_while_async_scan_is_blocked(self):
        current = [datetime(2026, 12, 28, 0, 0, tzinfo=UTC)]
        ticks = [0]
        gate = threading.Event()
        started = threading.Event()
        done = threading.Event()
        scan_calls = []
        blocked_ticks = []

        row = rules.Row(
            slug="us-x-iran-effective-ceasefire-continues-through-"
            "december-31-20261130",
            symbol="IRAN-YES.POLYMARKET", side="YES", question="?",
            token="tok-iran", end=datetime(2026, 12, 31, 0, 0, tzinfo=UTC),
            game_start=None, bid=Decimal("0.875"), ask=Decimal("0.88"),
            asks=[(Decimal("0.88"), Decimal("5000"))], theme="iran",
        )

        def scan(now):
            scan_calls.append(now)
            if len(scan_calls) == 1:
                return []
            started.set()
            begin = ticks[0]
            gate.wait(5)
            blocked_ticks.append(ticks[0] - begin)
            done.set()
            return [row]

        def clock():
            return current[0]

        def call(method, url):
            return 200, {"time": iso(current[0])}

        def pause(seconds):
            ticks[0] += 1
            current[0] += timedelta(seconds=seconds)
            count = ticks[0]
            if count == 21:
                self.assertTrue(started.wait(2))
            if count == 28:
                gate.set()
            if count == 30:
                self.assertTrue(done.wait(2))
                time.sleep(0.02)
            if count >= 45:
                stop["flag"] = True

        stop = {"flag": False}
        venues = {
            slot: SimpleNamespace(
                instrument=lambda symbol: {
                    "tradable": True, "resolution_status": "open",
                    "price_increment": "0.001", "qty_increment": "0.01",
                    "min_qty": "0.01", "asset_class": "prediction",
                }
            )
            for slot in fleet.SLOTS
        }
        keys = {}
        for slot in fleet.SLOTS:
            keys[f"{slot}_HANDLE"] = f"h-{slot}"
            keys[f"{slot}_KEY"] = f"k-{slot}"
        commits = self.dir / "commits.env"
        commits.write_text("", encoding="utf-8")
        code = fleet.run(
            keys, venues=venues, stop=stop, scan=scan,
            books=lambda tokens: {}, call=call, now_fn=clock, sleep=pause,
            commits_path=commits,
            recover=lambda st, venue, rows: st,
        )
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(scan_calls), 2)
        self.assertGreater(blocked_ticks[0], 0)
        self.assertGreater(ticks[0], 30)
        saved = state.load("S1")
        self.assertEqual(saved["phase"], "BUY")
        self.assertEqual(saved["symbol"], "IRAN-YES.POLYMARKET")
        self.assertEqual(saved["theme"], "iran")


    def test_all_stop_cancels_resting_order_and_never_submits(self):
        venue = FakeVenue()
        body = {
            "client_order_id": "mf1..1",
            "symbol": "IRAN-YES.POLYMARKET",
            "asset_class": "prediction",
            "side": "buy",
            "type": "limit",
            "qty": "10",
            "limit_price": "0.89",
            "time_in_force": "gtc",
        }
        order = venue.seed_order(body, status="accepted")
        st = state.defaults("S1")
        st.update(phase="HOLD", symbol=body["symbol"], token="tok-s1",
                  order_id=order["id"], pending=body)
        state.save("S1", st)
        current = [ALL_STOP]
        ticks = [0]

        def pause(seconds):
            ticks[0] += 1
            current[0] += timedelta(seconds=seconds)
            if ticks[0] >= 2:
                stop["flag"] = True

        stop = {"flag": False}
        venues = {slot: venue for slot in fleet.SLOTS}
        keys = {}
        for slot in fleet.SLOTS:
            keys[f"{slot}_HANDLE"] = f"h-{slot}"
            keys[f"{slot}_KEY"] = f"k-{slot}"
        commits = self.dir / "commits.env"
        commits.write_text("", encoding="utf-8")
        code = fleet.run(
            keys, venues=venues, stop=stop, scan=lambda now: [],
            books=lambda tokens: {}, now_fn=lambda: current[0],
            sleep=pause, commits_path=commits,
            recover=lambda st, venue, rows: st,
        )
        self.assertEqual(code, 0)
        self.assertEqual(venue.orders[order["id"]]["status"], "cancelled")
        self.assertEqual(venue.submit_count, 0)
        saved = state.load("S1")
        self.assertEqual(saved["order_id"], "")
        self.assertIsNone(saved["pending"])
        self.assertEqual(ticks[0], 2)


class RunTickTests(StateDirCase):
    def test_bad_slot_is_logged_and_other_slots_still_poll(self):
        now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        state.save_leader("S1")
        states = {}
        venues = {}
        for slot in fleet.SLOTS:
            st = state.defaults(slot)
            st.update(
                phase="HOLD", symbol=f"{slot}-YES.POLYMARKET",
                token=f"tok-{slot}", band=["0.80", "0.95"],
                last_hold_poll="",
            )
            states[slot] = st
            venues[slot] = FakeVenue()
        def boom(method, stage):
            if method == "account" and stage == "before":
                raise RuntimeError("boom")

        venues["S2"] = FakeVenue(hook=boom)
        leader_calls = venues["S1"].calls
        books = {
            f"tok-{slot}": (
                [(Decimal("0.88"), Decimal("1000"))],
                [(Decimal("0.885"), Decimal("1000"))],
            )
            for slot in fleet.SLOTS
        }
        rows = fleet.run_tick(
            now, states, venues, [], lambda symbol: {},
            books_fn=lambda tokens: books,
            pause=lambda seconds: None,
        )
        self.assertEqual(rows, [])
        self.assertEqual(leader_calls, [])
        self.assertEqual(states["S1"]["last_hold_poll"], "")
        self.assertEqual(states["S3"]["last_hold_poll"], iso(now))
        self.assertEqual(state.load("S3")["last_hold_poll"], iso(now))
        errors = [rec for rec in self.log_records() if rec["event"] == "error"]
        self.assertTrue(any(rec["slot"] == "S2" for rec in errors))


class CanAssignTests(StateDirCase):
    def states(self):
        result = {}
        for slot in fleet.SLOTS:
            st = state.defaults(slot)
            st.update(phase="HALT", base_filled=True, s5_count=2,
                      roll_used=True)
            result[slot] = st
        return result

    def test_free_base_slot_needs_not_filled_and_before_cutoff(self):
        states = self.states()
        states["S2"].update(phase="FREE", base_filled=False)
        self.assertTrue(fleet.can_assign(states, BASE_ENTRY_END -
                                         timedelta(seconds=1)))
        self.assertFalse(fleet.can_assign(states, BASE_ENTRY_END))
        states["S2"]["base_filled"] = True
        self.assertFalse(fleet.can_assign(states, BASE_ENTRY_END -
                                          timedelta(seconds=1)))
        states["S4"].update(phase="FREE", base_filled=False,
                            cooldown_date="2026-12-28")
        self.assertFalse(
            fleet.can_assign(states, datetime(2026, 12, 28, 1,
                                              tzinfo=UTC))
        )

    def test_roll_window_needs_unrolled_non_leader_slot(self):
        states = self.states()
        state.save_leader("S1")
        now = ROLL_FROM + timedelta(minutes=1)
        self.assertFalse(fleet.can_assign(states, now))
        states["S3"].update(phase="HOLD", roll_used=False)
        self.assertTrue(fleet.can_assign(states, now))
        states["S3"]["phase"] = "HALT"
        self.assertFalse(fleet.can_assign(states, now))


if __name__ == "__main__":
    unittest.main()
