"""Fault and crash stress simulation using the real engine (P5).

Each row runs 400 seeded trials against FakeVenue with request faults and
process crashes. A crash discards memory state and reloads the last save.
The virtual clock advances through fake_sleep, and every trial has a hard
step cap so a deadlock fails instead of hanging.
"""

import os
import random
import re
import sys
import tempfile
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from bot import engine, state
from tests.fake_venue import Crash, FakeVenue

UTC = timezone.utc
START = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
SEEDS = tuple(range(1, 401))
STEP_CAP = 5000
TICK_SECONDS = 15
COMMIT8 = "abc12345"
ROWS = (
    (0.0, 0.0),
    (0.05, 0.02),
    (0.20, 0.05),
    (0.40, 0.10),
)
CID_RE = re.compile(rf"mf1\.{COMMIT8}\.(\d+)")


class VirtualClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=float(seconds))


def initial_state():
    st = state.defaults("S1")
    st.update(
        commit8=COMMIT8,
        phase="BUY",
        symbol="SIM-YES.POLYMARKET",
        token="tok-sim",
        slug="sim-contract",
        theme="sim",
        end="2027-01-02T11:00:00Z",
        inc="0.001",
        band=["0.80", "0.95"],
    )
    return st


def run_trial(seed, fault_rate, crash_rate):
    venue_rng = random.Random(seed * 1009 + 3)
    crash_rng = random.Random(seed * 7919 + 17)

    def hook(method, stage):
        if crash_rate > 0 and crash_rng.random() < crash_rate:
            raise Crash(f"{method}:{stage}")

    venue = FakeVenue(
        cash="100000",
        rng=venue_rng,
        fault_rate=fault_rate,
        post_accept_share=0.5,
        hook=hook,
    )
    st = initial_state()
    last_save = {"state": deepcopy(st)}

    def save():
        last_save["state"] = deepcopy(st)

    clock = VirtualClock(START)
    steps = 0
    assertion_errors = 0
    runtime_errors = 0
    n_regressed = False
    max_n = 0
    error_text = ""
    reached_hold = False
    while steps < STEP_CAP:
        steps += 1
        try:
            engine.step(st, venue, venue.book(), clock, clock.sleep, save)
        except Crash:
            st = deepcopy(last_save["state"])
        except AssertionError as exc:
            assertion_errors += 1
            error_text = f"AssertionError: {exc}"
            break
        except Exception as exc:
            runtime_errors += 1
            error_text = f"{type(exc).__name__}: {exc}"
            break
        current_n = int(st.get("n") or 0)
        if current_n < max_n:
            n_regressed = True
        else:
            max_n = current_n
        if (st.get("phase") == "HOLD" and not st.get("pending")
                and not st.get("order_id")):
            reached_hold = True
            break
        clock.sleep(TICK_SECONDS)
    order_ns = []
    ids_ok = True
    for order in venue.orders.values():
        match = CID_RE.fullmatch(str(order.get("client_order_id", "")))
        if match is None:
            ids_ok = False
            continue
        order_ns.append(int(match.group(1)))
    expected = set(range(1, int(st.get("n") or 0) + 1))
    n_unique = (
        ids_ok
        and not n_regressed
        and len(order_ns) == len(set(order_ns))
        and set(order_ns) == expected
        and len(venue.orders) == len(venue.by_cid)
        and int(st.get("n") or 0) == len(order_ns)
        and st.get("pending") is None
        and not st.get("order_id")
    )
    starting = venue.starting_cash
    deployed = float((starting - venue.cash) / starting)
    return {
        "seed": seed,
        "reached_hold": reached_hold,
        "steps": steps,
        "assertion_errors": assertion_errors,
        "runtime_errors": runtime_errors,
        "error_text": error_text,
        "deployed": deployed,
        "fills": len(venue.fills),
        "n_unique": n_unique,
        "orders": len(venue.orders),
    }


def run_row(fault_rate, crash_rate):
    trials = [
        run_trial(seed, fault_rate, crash_rate)
        for seed in SEEDS
    ]
    reached = sum(1 for t in trials if t["reached_hold"])
    assertions = sum(t["assertion_errors"] for t in trials)
    runtime_errors = sum(t["runtime_errors"] for t in trials)
    min_deployed = min(t["deployed"] for t in trials)
    min_fills = min(t["fills"] for t in trials)
    n_unique = sum(1 for t in trials if t["n_unique"])
    max_steps = max(t["steps"] for t in trials)
    errors = [t["error_text"] for t in trials if t["error_text"]]
    return {
        "fault_rate": fault_rate,
        "crash_rate": crash_rate,
        "reached": reached,
        "trials": len(trials),
        "assertions": assertions,
        "runtime_errors": runtime_errors,
        "min_deployed": min_deployed,
        "min_fills": min_fills,
        "n_unique": n_unique,
        "max_steps": max_steps,
        "errors": errors[:2],
    }


def row_gates(summary):
    total = summary["trials"]
    checks = [
        ("reach_hold", summary["reached"] == total,
         f"{summary['reached']}/{total}"),
        ("zero_assertion_errors", summary["assertions"] == 0,
         f"{summary['assertions']}"),
        ("zero_runtime_errors", summary["runtime_errors"] == 0,
         f"{summary['runtime_errors']}"),
        ("deployed", summary["min_deployed"] >= 0.975,
         f"min={summary['min_deployed']:.4f}"),
        ("fills", summary["min_fills"] >= 10,
         f"min={summary['min_fills']}"),
        ("no_n_reused", summary["n_unique"] == total,
         f"{summary['n_unique']}/{total}"),
        ("step_cap", summary["max_steps"] <= STEP_CAP,
         f"max={summary['max_steps']}"),
    ]
    return checks


def main():
    tmp = tempfile.TemporaryDirectory()
    old_std = os.environ.get("STATE_DIR")
    os.environ["STATE_DIR"] = tmp.name

    def noop_log(*args, **kwargs):
        return None

    original_log = state.log
    state.log = noop_log
    try:
        summaries = []
        for fault_rate, crash_rate in ROWS:
            summary = run_row(fault_rate, crash_rate)
            summaries.append(summary)
            print(
                f"row request_fault={fault_rate:.2f} "
                f"crash_rate={crash_rate:.2f} "
                f"hold={summary['reached']}/{summary['trials']} "
                f"assertions={summary['assertions']} "
                f"runtime_errors={summary['runtime_errors']} "
                f"min_deployed={summary['min_deployed']:.4f} "
                f"min_fills={summary['min_fills']} "
                f"n_unique={summary['n_unique']}/{summary['trials']} "
                f"max_steps={summary['max_steps']}"
            )
            if summary["errors"]:
                print("  errors:", "; ".join(summary["errors"]))
        failed = 0
        for summary in summaries:
            label = (
                f"row fault={summary['fault_rate']:.2f} "
                f"crash={summary['crash_rate']:.2f}"
            )
            for name, passed, detail in row_gates(summary):
                status = "PASS" if passed else "FAIL"
                print(f"{status} {label} {name}: {detail}")
                if not passed:
                    failed += 1
        total_trials = sum(s["trials"] for s in summaries)
        if failed:
            print(f"FAILED {failed} gates")
            return 1
        print(f"PASS all gates across {total_trials} trials")
        return 0
    finally:
        state.log = original_log
        if old_std is None:
            os.environ.pop("STATE_DIR", None)
        else:
            os.environ["STATE_DIR"] = old_std
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
