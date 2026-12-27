"""Read-only status table for the five fleet slots (P9)."""

import sys
from decimal import Decimal

from . import bind, fleet, state
from .venue import Venue

ELIGIBLE_FILLS = 10
ELIGIBLE_SHARE = Decimal("0.80")


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _share(gates):
    accepted = _int(gates.get("orders_accepted"))
    tagged = _int(gates.get("tagged_orders"))
    if accepted <= 0:
        return Decimal("0.0")
    return Decimal(tagged) / Decimal(accepted)


def _slot_row(slot, keys, venue_cls, out):
    errors = []
    try:
        st = state.load(slot)
    except Exception as exc:
        st = {}
        errors.append(f"state: {exc}")
    handle = keys.get(f"{slot}_HANDLE")
    key = keys.get(f"{slot}_KEY")
    equity = "?"
    score = None
    gates = None
    eligible = False
    venue = None
    if not handle or not key:
        errors.append("missing credentials")
    else:
        try:
            venue = venue_cls(handle, key)
        except Exception as exc:
            errors.append(f"venue: {exc}")
    if venue is not None:
        try:
            acct = venue.account()
            raw = acct.get("equity", "?") if isinstance(acct, dict) else "?"
            equity = str(raw)
        except Exception as exc:
            errors.append(f"account: {exc}")
        try:
            window = venue.window()
            if not isinstance(window, dict):
                raise ValueError("window must be a dict")
            score = fleet.projected(window)
            gates = window.get("gates")
            if not isinstance(gates, dict):
                raise ValueError("window has no gates")
        except Exception as exc:
            errors.append(f"window: {exc}")
            gates = None
    fills = out_class = pre_window = 0
    share = Decimal("0.0")
    if gates is not None:
        fills = _int(gates.get("window_fills"))
        out_class = _int(gates.get("out_of_class_fills"))
        pre_window = _int(gates.get("pre_window_fills"))
        share = _share(gates)
        eligible = (
            fills >= ELIGIBLE_FILLS
            and share >= ELIGIBLE_SHARE
            and out_class == 0
            and pre_window == 0
        )
    score_text = "?" if score is None else f"{score:.4f}"
    parts = [
        slot,
        f"phase={st.get('phase', '?')}",
        f"symbol={st.get('symbol', '')}",
        f"equity={equity}",
        f"projected_score={score_text}",
        f"window_fills={fills}",
        f"tagged_share={share:.2f}",
        f"out_of_class_fills={out_class}",
        f"pre_window_fills={pre_window}",
        f"ELIGIBLE={'YES' if eligible else 'NO'}",
    ]
    if errors:
        parts.append("ERROR=" + "; ".join(errors))
    print(" ".join(parts), file=out)
    return eligible, score


def main(keys_path=None, commits_path=None, repo_dir=None, venue_cls=None,
         out=None):
    """Print the read-only slot table and BEST line; return exit code."""
    stream = out or sys.stdout
    try:
        if keys_path is None:
            keys = bind.load_keys()
        else:
            keys = bind.load_keys(keys_path)
    except (OSError, ValueError) as exc:
        print(f"keys: {exc}", file=sys.stderr)
        return 1
    try:
        commits = fleet.load_full_commits(commits_path)
    except (OSError, ValueError) as exc:
        print(f"commits: {exc}", file=sys.stderr)
        return 1
    factory = venue_cls or Venue
    scores = {}
    for slot in fleet.SLOTS:
        eligible, score = _slot_row(slot, keys, factory, stream)
        if eligible and score is not None:
            scores[slot] = score
    if not scores:
        print("BEST NONE", file=stream)
        return 0
    best = fleet.leader(scores)
    full = commits.get(best, "")
    suffix = f" {full}" if full else ""
    print(f"BEST {best}{suffix}", file=stream)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
