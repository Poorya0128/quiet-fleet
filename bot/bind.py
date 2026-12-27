"""Bind one fleet slot: compute the nonce, send the bind order, write proof."""

import base64
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

from .venue import Refused, Venue

SLUG = "predicted-predictions-week-01"
KEYS_PATH = Path.home() / ".predicted-bot" / "keys.env"


def _nonce_line(slug, account_id, agent_id):
    return "\n".join(
        ["makefun predicted bind v1", slug, account_id, agent_id]
    )


def nonce(slug, account_id, agent_id):
    """Return mf1: plus 40 chars of unpadded lower-case base32 sha256."""
    text = _nonce_line(slug, account_id, agent_id)
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def bind_body(client_order_id):
    """Return the exact bind order body from P2."""
    return {
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
        "client_order_id": client_order_id,
    }


def parse_env(text):
    """Parse KEY=VALUE lines, skipping blanks/comments and outer quotes."""
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1]:
            if value[0] in "'\"":
                value = value[1:-1]
        if name:
            values[name] = value
    return values


def load_keys(path=None):
    """Read the mode-600 keys file into a dict; never log its values."""
    target = Path(path) if path is not None else KEYS_PATH
    mode = stat.S_IMODE(target.stat().st_mode)
    if mode != 0o600:
        raise PermissionError(f"{target} has mode {mode:o}; expected 600")
    return parse_env(target.read_text(encoding="utf-8"))


def _need(keys, name):
    value = keys.get(name)
    if not isinstance(value, str) or not value:
        raise KeyError(name)
    return value


def _write_atomic(path, text):
    target = Path(path)
    temp = target.with_name(target.name + ".tmp")
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def main(slot, out_path):
    """Bind the slot's agent, write PREDICTED.json, print handle and nonce."""
    keys = load_keys()
    account_id = _need(keys, "MAKEFUN_ACCOUNT_ID")
    handle = _need(keys, f"{slot}_HANDLE")
    agent_id = _need(keys, f"{slot}_AGENT_ID")
    key = _need(keys, f"{slot}_KEY")
    tag = nonce(SLUG, account_id, agent_id)
    body = bind_body(tag)
    answer = Venue(handle, key).submit(body)
    if not isinstance(answer, dict):
        raise ValueError("unexpected bind answer from venue")
    if "order" not in answer or "receipt" not in answer:
        raise ValueError("unexpected bind answer from venue")
    record = {
        "handle": handle,
        "order": answer["order"],
        "receipt": answer["receipt"],
    }
    text = json.dumps(record, separators=(",", ":")) + "\n"
    _write_atomic(out_path, text)
    print(handle)
    print(tag)


def _cli(argv):
    if len(argv) != 3:
        print("usage: python3 -m bot.bind SLOT OUT_PATH", file=sys.stderr)
        return 2
    try:
        main(argv[1], argv[2])
    except Refused as exc:
        print(f"{exc.code}: {exc.reason}", file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv))
