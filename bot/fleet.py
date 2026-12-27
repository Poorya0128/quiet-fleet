"""Fleet loop: slot assignment, leader choice and the final roll.

Times are timezone-aware UTC datetimes. `bids` in roll() maps a symbol
to its best bid (Decimal or decimal string). State dictionaries follow
bot.state.defaults(); returns from assign() and roll() list only the
states that changed.
"""

import os
import queue
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import bind, engine, market, net, rules, score, state
from .const import (
    ALL_STOP, BANDS, BASE_ENTRY_END, ROLL_BUY_END, ROLL_FROM,
    ROLL_MIN_EQUITY, S5_END_MAX, S5_MAX_COUNT, SCAN_S, SELL_MIN_BID,
    TICK_S,
)
from .venue import Refused, Venue

SLOTS = ("S1", "S2", "S3", "S4", "S5")
ROLL_WAIT_UNTIL = datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc)
ROLL_BID_FLOOR = Decimal("0.015")
COMMITS_PATH = Path.home() / ".predicted-bot" / "commits.env"


def projected(window):
    """Score the window splits; missing days are padded to eight."""
    splits = list((window or {}).get("splits") or [])
    splits = [split for split in splits if isinstance(split, dict)]
    if any(split.get("day") for split in splits):
        splits.sort(key=lambda split: str(split.get("day") or ""))
    returns = [float(split.get("return", 0)) for split in splits]
    rfs = [float(split.get("rf", 0)) for split in splits]
    return score.score(returns, rfs)


def leader(scores):
    """Return the highest-scoring slot; a tie goes to the lower name."""
    if not scores:
        raise ValueError("scores must not be empty")
    return min(scores, key=lambda slot: (-float(scores[slot]), str(slot)))


def _stored_leader():
    stored = state.load_leader()
    return stored if stored in SLOTS else None


def _iso(value):
    if isinstance(value, datetime):
        stamp = value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value or "")


def _after_date(raw):
    """Return a date or None from an S5 s5_last_end state value."""
    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return date.fromisoformat(text[:10])
    return stamp.date()


def _themes(st):
    found = set()
    for name in st.get("themes") or []:
        if name:
            found.add(name)
    current = st.get("theme")
    if current:
        found.add(current)
    return found


def _states_by_slot(states):
    by_slot = {}
    if isinstance(states, dict):
        if states.get("slot") in SLOTS and "phase" in states:
            return {states["slot"]: states}
        for slot, st in states.items():
            if slot in SLOTS and isinstance(st, dict):
                by_slot[slot] = st
        return by_slot
    for st in states or []:
        slot = st.get("slot") if isinstance(st, dict) else None
        if slot in SLOTS:
            by_slot[slot] = st
    return by_slot


def _used(by_slot, slots):
    used = set()
    for slot in slots:
        st = by_slot.get(slot)
        if st is not None:
            used.update(_themes(st))
    return used


def _valid_instrument(inst):
    return (
        isinstance(inst, dict)
        and inst.get("tradable") is True
        and inst.get("resolution_status") == "open"
    )


def _choose(rows, slot, used, now, after, instrument):
    """Pick a row whose instrument is tradable and open, or (None, None)."""
    candidates = list(rows or [])
    while candidates:
        row = rules.pick(candidates, slot, used, now, after)
        if row is None:
            return None, None
        try:
            inst = instrument(row.symbol)
        except Refused:
            candidates = [item for item in candidates if item is not row]
            continue
        if _valid_instrument(inst):
            return row, inst
        candidates = [item for item in candidates if item is not row]
    return None, None


def _dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        stamp = value
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _row_end(row):
    start = getattr(row, "game_start", None)
    if start is not None:
        return start + timedelta(hours=4)
    return getattr(row, "end", None)


def _fill_contract(st, row, inst, band_name):
    start = getattr(row, "game_start", None)
    end = _row_end(row)
    theme = getattr(row, "theme", "") or ""
    st["symbol"] = row.symbol
    st["token"] = getattr(row, "token", "") or ""
    st["slug"] = getattr(row, "slug", "") or ""
    st["theme"] = theme
    st["end"] = _iso(end)
    st["game_start"] = _iso(start) if start is not None else ""
    raw_inc = inst.get("price_increment")
    st["inc"] = "" if raw_inc in (None, "") else str(raw_inc)
    low, high = BANDS[band_name]
    st["band"] = [str(low), str(high)]
    st["phase"] = "BUY"
    st["c0"] = ""
    st["paused_since"] = ""
    st["pending"] = None
    st["order_id"] = ""
    st["rejects"] = 0
    st["wait_until"] = ""
    st["hard_cap"] = ""
    st["gone"] = 0
    st["note"] = ""
    st["last_hold_poll"] = ""
    st["base_filled"] = False
    st["sell_reason"] = None
    themes = st.get("themes")
    if not isinstance(themes, list):
        themes = []
        st["themes"] = themes
    if theme and theme not in themes:
        themes.append(theme)


def assign(states, rows, now, instrument):
    """Give FREE slots a contract in S1..S5 order; save and return changed."""
    by_slot = _states_by_slot(states)
    changed = []
    today = now.date().isoformat()
    for slot in SLOTS:
        st = by_slot.get(slot)
        if st is None:
            continue
        if st.get("phase", "FREE") != "FREE" or st.get("pending"):
            continue
        cooldown = str(st.get("cooldown_date") or "")
        if cooldown == today:
            continue
        if slot == "S5":
            if int(st.get("s5_count") or 0) >= S5_MAX_COUNT:
                continue
            if now >= S5_END_MAX:
                continue
            used = _used(by_slot, SLOTS)
            after = _after_date(st.get("s5_last_end"))
        else:
            if st.get("base_filled") or now >= BASE_ENTRY_END:
                continue
            used = _used(by_slot, SLOTS[:4])
            after = None
        row, inst = _choose(rows, slot, used, now, after, instrument)
        if row is None:
            continue
        _fill_contract(st, row, inst, slot)
        if slot == "S5":
            st["s5_count"] = int(st.get("s5_count") or 0) + 1
            end = _dt(st.get("end"))
            st["s5_last_end"] = end.date().isoformat() if end else ""
        state.save(slot, st)
        changed.append(st)
    return changed


def _bid(bids, symbol):
    if not symbol or not isinstance(bids, dict):
        return None
    raw = bids.get(symbol)
    if raw in (None, ""):
        return None
    try:
        return raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None


def _wait_done(by_slot, bids, now):
    if now >= ROLL_WAIT_UNTIL:
        return True
    for slot in SLOTS[:4]:
        st = by_slot.get(slot)
        if st is None or st.get("phase", "FREE") in ("FREE", "HALT"):
            continue
        bid = _bid(bids, str(st.get("symbol") or ""))
        if bid is not None:
            if bid >= SELL_MIN_BID or bid <= ROLL_BID_FLOOR:
                continue
            return False
        end = _dt(st.get("end"))
        if end is not None and now > end:
            continue
        return False
    return True


def _equity(equities, slot):
    if not isinstance(equities, dict):
        return None
    raw = equities.get(slot)
    if raw in (None, ""):
        return None
    try:
        return raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None


def roll(states, scores, equities, bids, rows, now, instrument,
         locked_leader):
    """Run the section 3.9 roll; equities maps slot -> current equity."""
    if not (ROLL_FROM <= now < ROLL_BUY_END):
        return []
    by_slot = _states_by_slot(states)
    if not _wait_done(by_slot, bids, now):
        return []
    stored = _stored_leader()
    if stored:
        top = stored
    elif locked_leader in SLOTS:
        top = locked_leader
        state.save_leader(top)
        state.log("fleet", "leader", leader=top)
    else:
        if not scores:
            return []
        top = leader(scores)
        state.save_leader(top)
        state.log("fleet", "leader", leader=top)
    changed = []
    pass_used = set()
    for slot in SLOTS:
        st = by_slot.get(slot)
        if st is None or slot == top:
            continue
        if st.get("phase") == "HALT" or st.get("pending"):
            continue
        if st.get("roll_used") or st.get("phase") == "SELL":
            continue
        equity = _equity(equities, slot)
        if equity is None or equity < Decimal(ROLL_MIN_EQUITY):
            continue
        used = _used(by_slot, SLOTS) | pass_used
        row, inst = _choose(rows, "ROLL", used, now, None, instrument)
        if row is None:
            continue
        if st.get("phase", "FREE") == "FREE":
            pass_used.add(row.theme)
            _fill_contract(st, row, inst, "ROLL")
            st["roll_used"] = True
            state.save(slot, st)
            changed.append(st)
            continue
        symbol = str(st.get("symbol") or "")
        bid = _bid(bids, symbol)
        holds = bool(st.get("theme") and symbol)
        if holds and bid is not None and bid >= SELL_MIN_BID:
            pass_used.add(row.theme)
            st["phase"] = "SELL"
            st["sell_reason"] = "roll"
            state.save(slot, st)
            changed.append(st)
    return changed


def _commits_path(path=None):
    if path is not None:
        return Path(path)
    override = os.environ.get("COMMITS_ENV")
    return Path(override) if override else COMMITS_PATH


def load_commit_env(path=None):
    """Parse commits.env using the shared KEY=VALUE rules."""
    target = _commits_path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return bind.parse_env(text)


def load_commits(path=None):
    """Read S1..S5 commit8 values, preferring Sx_COMMIT8."""
    env = load_commit_env(path)
    values = {}
    for slot in SLOTS:
        raw = env.get(f"{slot}_COMMIT8") or env.get(f"{slot}_COMMIT") or ""
        if raw:
            values[slot] = raw if len(raw) <= 8 else raw[:8]
    return values


def load_full_commits(path=None):
    """Read S1..S5 full commit values, preferring Sx_COMMIT."""
    env = load_commit_env(path)
    values = {}
    for slot in SLOTS:
        raw = env.get(f"{slot}_COMMIT") or env.get(f"{slot}_COMMIT8") or ""
        if raw:
            values[slot] = raw
    return values


def clock_offset(call=None, now_fn=None):
    """Return server minus local seconds from GET /v1/status, or raise."""
    caller = call or net.call
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    before = clock()
    status, payload = caller("GET", f"{market.PREDICTED}/v1/status")
    after = clock()
    if not (200 <= status < 300):
        raise net.Down(f"status HTTP {status}")
    stamp = None
    if isinstance(payload, dict):
        stamp = market.parse_time(payload.get("time"))
    if stamp is None:
        raise ValueError("status has no time")
    local = before + (after - before) / 2
    return (stamp - local).total_seconds()


def can_assign(states, now):
    """True while some slot can still be assigned (including the roll)."""
    by_slot = _states_by_slot(states)
    today = now.date().isoformat()
    for slot in SLOTS:
        st = by_slot.get(slot)
        if st is None or st.get("phase", "FREE") != "FREE" or st.get("pending"):
            continue
        if st.get("cooldown_date") == today:
            continue
        if slot == "S5":
            count = int(st.get("s5_count") or 0)
            latest = S5_END_MAX - timedelta(minutes=30)
            if count < S5_MAX_COUNT and now <= latest:
                return True
        elif not st.get("base_filled") and now < BASE_ENTRY_END:
            return True
    if ROLL_FROM <= now < ROLL_BUY_END:
        locked = _stored_leader()
        for slot, st in by_slot.items():
            if slot == locked or st.get("phase") == "HALT":
                continue
            if not st.get("roll_used"):
                return True
    return False


def startup(venues, rows, commits, recover=None):
    """Load states, enforce commit8, recover from the venue and save."""
    recover_fn = recover or engine.recover
    states = {}
    for slot in SLOTS:
        st = state.load(slot)
        file_commit = str(commits.get(slot, "") or "")
        saved = str(st.get("commit8") or "")
        if saved and saved != file_commit:
            print(f"{slot}: saved commit8 {saved} != {file_commit}",
                  file=sys.stderr)
            raise SystemExit(4)
        st["commit8"] = file_commit
        recover_fn(st, venues[slot], rows)
        state.save(slot, st)
        states[slot] = st
    return states


def _make_venues(keys, venue_cls=None):
    factory = venue_cls or Venue
    venues = {}
    for slot in SLOTS:
        handle = keys.get(f"{slot}_HANDLE")
        key = keys.get(f"{slot}_KEY")
        if not handle or not key:
            raise KeyError(f"{slot} credentials missing")
        venue = factory(handle, key)
        if hasattr(venue, "tries"):
            venue.tries = 1
        venues[slot] = venue
    return venues


def _held_tokens(states):
    tokens = []
    for slot in SLOTS:
        st = states.get(slot) or {}
        token = st.get("token")
        if st.get("phase") != "FREE" and token and token not in tokens:
            tokens.append(token)
    return tokens


def _bids(states, book_map):
    """Map each held symbol to its best bid from the fetched books."""
    bids = {}
    for slot in SLOTS:
        st = states.get(slot) or {}
        symbol, token = st.get("symbol"), st.get("token")
        levels = book_map.get(token) if token else None
        if symbol and levels and levels[0]:
            bids[symbol] = levels[0][0][0]
    return bids


def _equities(venues):
    equities = {}
    for slot in SLOTS:
        raw = None
        try:
            acct = venues[slot].account()
            raw = acct.get("equity") if isinstance(acct, dict) else None
        except Exception as exc:
            _error(slot, "account", exc)
        try:
            equities[slot] = (
                Decimal("0") if raw in (None, "") else Decimal(str(raw))
            )
        except (InvalidOperation, ValueError):
            equities[slot] = Decimal("0")
    return equities


def _scores(venues):
    scores = {}
    for slot in SLOTS:
        try:
            scores[slot] = projected(venues[slot].window())
        except Exception as exc:
            _error(slot, "window", exc)
    return scores


def _error(slot, where, exc):
    state.log(slot, "error", where=where, error=str(exc))


def run_tick(now, states, venues, rows, instrument, *, books_fn, pause,
             locked_leader=None):
    """Run one trading tick using the current rows snapshot."""
    book_map = {}
    tokens = _held_tokens(states)
    if tokens:
        try:
            fetched = books_fn(tokens)
            if isinstance(fetched, dict):
                book_map = fetched
        except Exception as exc:
            _error("fleet", "books", exc)
    locked = locked_leader
    if locked is None:
        locked = _stored_leader()
    if locked not in SLOTS:
        locked = None
    clock = lambda: now
    for slot in SLOTS:
        st = states.get(slot)
        if st is None:
            continue
        if slot == locked:
            continue
        token = st.get("token") if st.get("phase") != "FREE" else ""
        book = book_map.get(token) if token else None
        save = lambda slot=slot, st=st: state.save(slot, st)
        try:
            engine.step(st, venues[slot], book, clock, pause, save)
        except Exception as exc:
            _error(slot, "step", exc)
    live = [states[slot] for slot in SLOTS if slot in states]
    try:
        assign(live, rows, now, instrument)
    except Exception as exc:
        _error("fleet", "assign", exc)
    if ROLL_FROM <= now < ROLL_BUY_END:
        equities = _equities(venues)
        scores = _scores(venues)
        bids = _bids(states, book_map)
        try:
            roll(live, scores, equities, bids, rows, now, instrument,
                 locked)
        except Exception as exc:
            _error("fleet", "roll", exc)
    return rows


class ScanWorker:
    """Daemon driver running scan() on a bounded one-worker pool."""

    def __init__(self, scan_fn):
        self.scan_fn = scan_fn
        self._pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="fleet-scan"
        )
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._busy = False
        self._closed = False
        self._snapshot = None
        self._thread = threading.Thread(
            target=self._loop, name="fleet-scan-driver", daemon=True
        )
        self._thread.start()

    def busy(self):
        with self._lock:
            return self._busy

    def request(self, now):
        with self._lock:
            if self._busy or self._closed:
                return False
            self._busy = True
        self._queue.put(now)
        return True

    def take(self):
        with self._lock:
            snap = self._snapshot
            self._snapshot = None
        return snap

    def _loop(self):
        while True:
            now = self._queue.get()
            if now is None:
                return
            rows = None
            error = None
            try:
                future = self._pool.submit(self.scan_fn, now)
                rows = list(future.result() or [])
            except Exception as exc:
                error = exc
            with self._lock:
                if not self._closed:
                    self._snapshot = (rows, error)
                self._busy = False

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(None)
        self._pool.shutdown(wait=False, cancel_futures=True)


def _stopped(flag):
    if flag is None:
        return False
    if callable(flag):
        return bool(flag())
    if hasattr(flag, "is_set"):
        return bool(flag.is_set())
    if isinstance(flag, dict):
        return bool(flag.get("flag"))
    return bool(flag)


def run(keys, venues=None, *, stop=None, scan=None, books=None, call=None,
        now_fn=None, sleep=None, commits_path=None, recover=None):
    """Startup and loop; injectable dependencies keep tests offline."""
    flag = stop if stop is not None else {"flag": False}
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    scan_fn = scan or market.scan
    books_fn = books or market.books
    pause = sleep or time.sleep
    if venues is None:
        venues = _make_venues(keys)
    commits = load_commits(commits_path)
    started = clock()
    try:
        rows = list(scan_fn(started) or [])
    except Exception as exc:
        _error("fleet", "scan", exc)
        rows = []
    states = startup(venues, rows, commits, recover=recover)
    instrument = venues[SLOTS[0]].instrument
    offset = 0.0
    last_scan = started
    last_clock = None
    last_status = None
    stop_done = False
    worker = ScanWorker(scan_fn)
    try:
        while not _stopped(flag):
            local_now = clock()
            now = local_now + timedelta(seconds=offset)
            if now < ALL_STOP and (
                    last_clock is None
                    or (local_now - last_clock).total_seconds() >= 3600):
                try:
                    offset = clock_offset(call=call, now_fn=clock)
                    state.log("fleet", "clock", offset=round(offset, 3))
                except Exception as exc:
                    _error("fleet", "clock", exc)
                last_clock = local_now
                now = local_now + timedelta(seconds=offset)
            snap = worker.take()
            if snap is not None:
                new_rows, error = snap
                if error is not None:
                    _error("fleet", "scan", error)
                elif new_rows is not None:
                    rows = new_rows
            if now >= ALL_STOP:
                if not stop_done:
                    freeze = lambda: now
                    for slot in SLOTS:
                        st = states.get(slot)
                        if st is None:
                            continue
                        save = lambda slot=slot, st=st: state.save(slot, st)
                        try:
                            engine.step(
                                st, venues[slot], None, freeze, pause, save
                            )
                        except Exception as exc:
                            _error(slot, "all_stop", exc)
                    stop_done = True
                if last_status is None or (
                        now - last_status).total_seconds() >= 3600:
                    for slot in SLOTS:
                        st = states.get(slot) or {}
                        state.log(slot, "status", phase=st.get("phase"),
                                  symbol=st.get("symbol"))
                    last_status = now
            else:
                stop_done = False
                try:
                    rows = run_tick(
                        now, states, venues, rows, instrument,
                        books_fn=books_fn, pause=pause,
                    )
                except Exception as exc:
                    _error("fleet", "tick", exc)
                due = (now - last_scan).total_seconds() >= SCAN_S
                if due and can_assign(states, now):
                    if worker.request(now):
                        last_scan = now
            if _stopped(flag):
                break
            pause(TICK_S)
    finally:
        worker.close()
    for slot in SLOTS:
        st = states.get(slot)
        if st is not None:
            try:
                state.save(slot, st)
            except Exception as exc:
                _error(slot, "save", exc)
    return 0


def main():
    """Load keys, take the lock, run until stopped; returns exit code."""
    try:
        keys = bind.load_keys()
    except (OSError, ValueError) as exc:
        print(f"keys: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    lock_handle = state.lock()
    stop = {"flag": False}

    def _on_term(signum, frame):
        stop["flag"] = True

    installed = False
    try:
        previous = signal.signal(signal.SIGTERM, _on_term)
        installed = True
    except ValueError:
        pass
    try:
        return run(keys, stop=stop)
    except SystemExit:
        raise
    except Exception as exc:
        _error("fleet", "fatal", exc)
        print(f"fleet: {exc}", file=sys.stderr)
        return 1
    finally:
        if installed:
            signal.signal(signal.SIGTERM, previous)
        lock_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
