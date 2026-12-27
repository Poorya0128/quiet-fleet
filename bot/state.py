"""Atomic state files, an exclusive lock and JSONL logs."""

import errno
import fcntl
import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


def state_dir():
    """Return the folder from STATE_DIR, resolved on every call."""
    return Path(os.environ.get("STATE_DIR") or "state")


def defaults(slot):
    """Return a fresh state dictionary for one slot."""
    return {
        "slot": slot,
        "commit8": "",
        "n": 0,
        "phase": "FREE",
        "symbol": "",
        "token": "",
        "slug": "",
        "theme": "",
        "end": "",
        "inc": "",
        "c0": "",
        "band": None,
        "paused_since": "",
        "pending": None,
        "order_id": "",
        "rejects": 0,
        "wait_until": "",
        "hard_cap": "",
        "gone": 0,
        "s5_count": 0,
        "s5_last_end": "",
        "roll_used": False,
        "themes": [],
        "note": "",
        "last_hold_poll": "",
        "game_start": "",
        "base_filled": False,
        "day_date": None,
        "day_start_equity": None,
        "sell_reason": None,
        "cooldown_date": None,
    }


def _encode(value):
    if isinstance(value, datetime):
        stamp = value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    raise TypeError(f"cannot encode {type(value).__name__}")


def _state_path(slot):
    return state_dir() / f"{slot}.json"


def load(slot):
    """Load one slot; rename corrupt JSON to .bad and fill defaults."""
    path = _state_path(slot)
    raw = None
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("state must be a JSON object")
    except FileNotFoundError:
        raw = None
    except ValueError:
        os.replace(path, path.with_suffix(".bad"))
        raw = None
    data = defaults(slot)
    if raw is not None:
        for name in data:
            if name in raw:
                data[name] = raw[name]
    data["slot"] = slot
    raw_themes = data.get("themes")
    if not isinstance(raw_themes, list):
        data["themes"] = []
    else:
        data["themes"] = list(dict.fromkeys(
            name for name in raw_themes
            if isinstance(name, str) and name
        ))
    return data


def save(slot, data):
    """Write .tmp, flush, fsync and atomically replace the state file."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slot}.json"
    tmp = folder / f"{slot}.json.tmp"
    payload = json.dumps(data, separators=(",", ":"), default=_encode) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_leader():
    """Return the persisted locked leader slot, or None."""
    path = state_dir() / "leader.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    if not isinstance(raw, dict):
        return None
    slot = raw.get("leader")
    return slot if isinstance(slot, str) and slot else None


def save_leader(slot):
    """Persist the locked leader slot atomically in state/leader.json."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "leader.json"
    tmp = folder / "leader.json.tmp"
    payload = json.dumps({"leader": slot}, separators=(",", ":")) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def lock():
    """Take the exclusive state lock or exit 3; keep the handle alive."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    handle = open(folder / "lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            raise SystemExit(3) from None
        raise
    return handle


_SECRET_WORDS = ("key", "secret", "password", "authorization", "token")


def log(slot, event, **fields):
    """Append one JSON line to log-YYYYMMDD.jsonl in UTC; drop key fields."""
    now = datetime.now(timezone.utc)
    record = {
        "time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "slot": slot,
        "event": event,
    }
    for name, value in fields.items():
        lowered = str(name).lower()
        if any(word in lowered for word in _SECRET_WORDS):
            continue
        record[name] = value
    line = json.dumps(record, separators=(",", ":"), default=_encode) + "\n"
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"log-{now.strftime('%Y%m%d')}.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
