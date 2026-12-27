"""One slot, one step: pending-order safety and BUY.

step(st, venue, book, now, sleep, save): now is a timezone-aware UTC
datetime; book is (bids, asks) sorted best-first with Decimal pairs, as
from market.books, or None/empty; sleep takes seconds; save is a
zero-argument callable persisting st. New orders are written to
st["pending"] and save() runs BEFORE any network call; retries reuse the
same body and client_order_id so the venue replays its first answer.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR

from . import rules, state
from .const import (
    ALL_STOP, BANDS, CHASE_MAX, FILL_WAIT_S, HOLD_POLL_S, LEFT_MIN,
    NEWS_DROP, PAUSE_MAX_S, REJECT_MAX, REJECT_WAIT_S, RESERVE,
    SELL_FLOOR, SELL_MAX_QTY, SELL_MIN_BID, SELL_PAD,
)
from .venue import Refused

_TERMINAL = {"filled", "cancelled", "rejected", "expired"}
_OPEN = {"accepted", "partially_filled"}


def _dec(value, default=None):
    if value is None or value == "":
        return default
    return value if isinstance(value, Decimal) else Decimal(str(value))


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


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(slot, event, **fields):
    state.log(slot, event, **fields)


def _clear_pending(st):
    st["pending"] = None
    st["order_id"] = ""


def _stop_active(slot):
    folder = state.state_dir()
    return (folder / "STOP").exists() or (folder / f"STOP_{slot}").exists()


def _usable(book):
    if not book:
        return None
    try:
        bids, asks = book
        bid, ask = Decimal(str(bids[0][0])), Decimal(str(asks[0][0]))
        sizes = (Decimal(str(bids[0][1])), Decimal(str(asks[0][1])))
    except (IndexError, TypeError, ValueError, InvalidOperation):
        return None
    if bid <= 0 or ask <= 0 or bid >= ask or min(sizes) <= 0:
        return None
    return bids, asks, bid, ask


def _to_hold(st, now):
    st["phase"] = "HOLD"
    st["wait_until"] = _iso(now + timedelta(seconds=HOLD_POLL_S))
    st["gone"] = 0


def _resolve(st, venue, sleep, save):
    if not st.get("order_id"):
        answer = venue.submit(st["pending"])
        st["order_id"] = answer["order"]["id"]
        st["rejects"] = 0
        save()
    sleep(FILL_WAIT_S)
    order = venue.order(st["order_id"])
    if order.get("status") in _OPEN:
        try:
            venue.cancel(st["order_id"])
        except Refused as exc:
            if exc.status != 409:
                raise
        sleep(1)
        order = venue.order(st["order_id"])
    if order.get("status") in _TERMINAL:
        _clear_pending(st)
        save()
        return True
    return False


def _buy(st, venue, book, now, sleep, save):
    acct = venue.account()
    cash = _dec(acct.get("cash"), Decimal("0"))
    equity = _dec(acct.get("equity"), Decimal("0"))
    left = cash - RESERVE * equity
    if left < Decimal(LEFT_MIN):
        _to_hold(st, now)
        save()
        return
    levels = _usable(book)
    if levels is None:
        return
    _, asks, _, ask = levels
    cost = rules.all_in_cost(ask)
    c0 = st.get("c0")
    if not c0:
        c0 = st["c0"] = str(cost)
        save()
    c0 = _dec(c0)
    if cost < c0 - NEWS_DROP:
        st["note"] = "news"
        _to_hold(st, now)
        save()
        return
    band = st.get("band") or BANDS.get(st.get("slot"))
    top = _dec(band[1]) if band and len(band) >= 2 else None
    paused = st.get("paused_since")
    if (top is not None and cost >= top) or cost > c0 + CHASE_MAX:
        changed = False
        if not paused:
            paused = st["paused_since"] = _iso(now)
            changed = True
        since = _dt(paused)
        if since is not None and (now - since).total_seconds() >= PAUSE_MAX_S:
            _to_hold(st, now)
            changed = True
        if changed:
            save()
        return
    if paused:
        st["paused_since"] = ""
        save()
    symbol = str(st.get("symbol") or "")
    inst = venue.instrument(symbol) or {}
    inc = _dec(st.get("inc") or inst.get("price_increment"))
    if inc is None or inc <= 0:
        inc = Decimal("0.001")
    limit = rules.limit_price(ask, inc)
    near = rules.near_usd(asks, ask)
    qty = rules.clip_qty(rules.clip_usd(near, left), limit)
    if st.get("hard_cap") not in (None, ""):
        cap = _dec(st.get("hard_cap"))
        if cap is not None:
            qty = min(qty, cap)
        st["hard_cap"] = ""
    min_qty = _dec(inst.get("min_qty"), Decimal("0.01"))
    if qty <= 0 or qty < min_qty:
        _log(st.get("slot", ""), "skip_qty", qty=str(qty),
             min_qty=str(min_qty))
        save()
        return
    notional = qty * limit
    if (inst.get("asset_class") != "prediction"
            or not symbol.endswith(".POLYMARKET")
            or notional > Decimal("0.25") * equity):
        _log(st.get("slot", ""), "guard", symbol=symbol,
             asset_class=inst.get("asset_class"), notional=str(notional),
             equity=str(equity))
        save()
        return
    n = int(st.get("n") or 0) + 1
    st["n"] = n
    st["pending"] = {
        "client_order_id": f"mf1.{st.get('commit8', '')}.{n}",
        "symbol": symbol, "asset_class": "prediction", "side": "buy",
        "type": "limit", "qty": str(qty), "limit_price": str(limit),
        "time_in_force": "gtc",
    }
    save()
    _resolve(st, venue, sleep, save)


def _clear_contract(st):
    for name in ("symbol", "token", "slug", "theme", "end", "inc", "c0",
                 "paused_since", "wait_until", "hard_cap", "note"):
        st[name] = ""
    st.update(phase="FREE", band=None, pending=None, order_id="",
              rejects=0, gone=0)


def _find_position(items, symbol):
    if not symbol:
        return None
    for pos in items or []:
        if pos.get("symbol") != symbol:
            continue
        try:
            qty = _dec(pos.get("qty"), Decimal("0"))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if qty is not None and qty > 0:
            return pos
    return None


def _sell_limit(raw, inc):
    steps = (raw / inc).to_integral_value(rounding=ROUND_FLOOR)
    cap = Decimal("1") - inc
    limit = min(steps * inc, cap)
    if limit < SELL_FLOOR:
        floor_steps = SELL_FLOOR / inc
        if floor_steps == floor_steps.to_integral_value():
            limit = min(SELL_FLOOR, cap)
    return limit


def recover(st, venue, rows):
    """Align state with the venue after a restart; leave pending for step."""
    st["n"] = max(int(st.get("n") or 0),
                  int(venue.max_n(st.get("commit8", "")) or 0))
    if st.get("phase") != "FREE":
        return st
    for pos in venue.positions() or []:
        if pos.get("asset_class") != "prediction":
            continue
        qty = _dec(pos.get("qty"), Decimal("0"))
        symbol = str(pos.get("symbol") or "")
        if not symbol or qty is None or qty == 0:
            continue
        st["phase"], st["symbol"], st["gone"] = "HOLD", symbol, 0
        for row in rows or []:
            if getattr(row, "symbol", None) != symbol:
                continue
            st["token"] = getattr(row, "token", "") or ""
            st["slug"] = getattr(row, "slug", "") or ""
            st["theme"] = theme = getattr(row, "theme", "") or ""
            end = getattr(row, "end", "")
            st["end"] = _iso(end) if isinstance(end, datetime) else end
            themes = st.setdefault("themes", [])
            if theme and theme not in themes:
                themes.append(theme)
            break
        break
    return st


def _hold(st, venue, now, save):
    pos = _find_position(venue.positions(), str(st.get("symbol") or ""))
    if pos is None:
        st["gone"] = int(st.get("gone") or 0) + 1
        if st["gone"] >= 2:
            _clear_contract(st)
            _log(st.get("slot", ""), "free", reason="settled")
            save()
            return
    else:
        st["gone"] = 0
    st["wait_until"] = _iso(now + timedelta(seconds=HOLD_POLL_S))
    save()


def _sell(st, venue, book, sleep, save):
    levels = _usable(book)
    if levels is None:
        return
    _, _, bid, _ = levels
    if bid < SELL_MIN_BID:
        return
    symbol = str(st.get("symbol") or "")
    pos = _find_position(venue.positions(), symbol)
    if pos is None:
        _clear_contract(st)
        save()
        return
    raw_qty = pos.get("qty")
    try:
        pos_qty = _dec(raw_qty, Decimal("0"))
    except (InvalidOperation, ValueError):
        pos_qty = Decimal("0")
    if pos_qty is None or pos_qty <= 0:
        _clear_contract(st)
        save()
        return
    inst = venue.instrument(symbol) or {}
    pos_class = pos.get("asset_class", "prediction")
    if (pos_class != "prediction"
            or inst.get("asset_class") != "prediction"
            or not symbol.endswith(".POLYMARKET")):
        _log(st.get("slot", ""), "guard", symbol=symbol,
             asset_class=inst.get("asset_class"))
        save()
        return
    inc = _dec(st.get("inc") or inst.get("price_increment"))
    if inc is None or inc <= 0:
        inc = Decimal("0.001")
    limit = _sell_limit(max(SELL_FLOOR, bid - SELL_PAD), inc)
    if pos_qty <= Decimal(SELL_MAX_QTY):
        qty_str = raw_qty if isinstance(raw_qty, str) else str(raw_qty)
    else:
        qty_str = str(SELL_MAX_QTY)
    n = int(st.get("n") or 0) + 1
    st["n"] = n
    st["pending"] = {
        "client_order_id": f"mf1.{st.get('commit8', '')}.{n}",
        "symbol": symbol, "asset_class": "prediction", "side": "sell",
        "type": "limit", "qty": qty_str, "limit_price": str(limit),
        "time_in_force": "gtc",
    }
    save()
    _resolve(st, venue, sleep, save)


def _refuse(st, venue, exc, now, save, depth=0):
    slot = st.get("slot", "")
    status = int(getattr(exc, "status", 0) or 0)
    code = str(getattr(exc, "code", "") or "")
    reason = str(getattr(exc, "reason", "") or "")
    details = getattr(exc, "details", None)
    details = details if isinstance(details, dict) else {}
    token = " ".join(str(part).lower() for part in (
        code, reason, details.get("reason", ""), details.get("code", "")))
    if status in (401, 403):
        st["phase"] = "HALT"
        st["note"] = "AUTH"
        _clear_pending(st)
        _log(slot, "AUTH", status=status, code=code)
        save()
        return
    if status == 409 or "idempotency_conflict" in token:
        pending = st.get("pending") or {}
        cid = pending.get("client_order_id", "") if isinstance(pending, dict) else ""
        try:
            found = venue.find(cid) if cid else None
        except Refused as other:
            if depth < 3:
                _refuse(st, venue, other, now, save, depth + 1)
            else:
                _clear_pending(st)
                save()
            return
        if found and found.get("id"):
            st["order_id"] = found["id"]
            _log(slot, "conflict", order_id=st["order_id"], cid=cid)
        else:
            _clear_pending(st)
            _log(slot, "conflict_missing", cid=cid)
        save()
        return
    if "volume_cap" in token or "size_cap" in token:
        max_qty = details.get("max_qty")
        if max_qty not in (None, ""):
            st["hard_cap"] = str(Decimal("0.98") * Decimal(str(max_qty)))
        st["wait_until"] = _iso(now + timedelta(seconds=REJECT_WAIT_S))
        _clear_pending(st)
        _log(slot, "volume_cap", max_qty=str(max_qty), status=status)
        save()
        return
    if "market_disputed" in token:
        _to_hold(st, now)
        _clear_pending(st)
        _log(slot, "market_disputed", status=status, code=code)
        save()
        return
    _clear_pending(st)
    st["rejects"] = int(st.get("rejects") or 0) + 1
    _log(slot, "refused", status=status, code=code, reason=reason,
         rejects=st["rejects"])
    if st["rejects"] >= REJECT_MAX:
        _to_hold(st, now)
    else:
        st["wait_until"] = _iso(now + timedelta(seconds=REJECT_WAIT_S))
    save()


def _run(st, venue, book, now, sleep, save):
    if _stop_active(st.get("slot", "")):
        order_id = st.get("order_id")
        if order_id:
            try:
                venue.cancel(order_id)
            except Refused:
                pass
        return
    wait = _dt(st.get("wait_until"))
    if st.get("phase") == "HALT" or (wait is not None and now < wait):
        return
    if st.get("pending"):
        if now >= ALL_STOP:
            _clear_pending(st)
            save()
            return
        _resolve(st, venue, sleep, save)
        return
    if now >= ALL_STOP:
        return
    phase = st.get("phase")
    if phase == "BUY":
        _buy(st, venue, book, now, sleep, save)
    elif phase == "HOLD":
        _hold(st, venue, now, save)
    elif phase == "SELL":
        _sell(st, venue, book, sleep, save)


def step(st, venue, book, now, sleep, save):
    """Advance one slot by one action in the guide's numbered order."""
    try:
        _run(st, venue, book, now, sleep, save)
    except Refused as exc:
        _refuse(st, venue, exc, now, save)
