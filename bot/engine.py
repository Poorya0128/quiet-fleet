"""One slot, one step: pending-order safety, BUY, HOLD, SELL and exits.

step(st, venue, book, clock, sleep, save): clock is a callable returning a
timezone-aware UTC datetime; book is (bids, asks) sorted best-first with
Decimal pairs, or None/empty; sleep takes seconds; save is a zero-argument
callable persisting st. New orders are saved in st["pending"] BEFORE any
network call; retries reuse the same body and client_order_id.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR

from . import net, rules, state
from .const import (
    ALL_STOP, BANDS, BREAKER_LOSS, BREAKER_SKIP_SLOTS, CHASE_MAX,
    FILL_WAIT_S, HARVEST_GAIN, HOLD_POLL_S, LEFT_MIN, LIMIT_PAD, NEWS_DROP,
    PAUSE_MAX_S, REJECT_MAX, REJECT_WAIT_S, RESERVE, ROLL_BUY_END,
    SELL_FLOOR, SELL_MAX_QTY, SELL_MIN_BID, SELL_PAD, STAGE_SCALE,
    STAGE_SPREAD, TICK_S,
)
from .venue import Refused

_TERMINAL = {"filled", "cancelled", "rejected", "expired"}
_OPEN = {"accepted", "partially_filled"}
_GAME_MARGIN = timedelta(minutes=10)
_ONE_TICK = timedelta(seconds=TICK_S)
_VOLATILE_LOW = Decimal("0.80")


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


def _now(clock):
    return clock() if callable(clock) else clock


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


def _conflict(exc):
    code = str(getattr(exc, "code", "") or "").lower()
    reason = str(getattr(exc, "reason", "") or "").lower()
    details = getattr(exc, "details", None)
    detail = ""
    if isinstance(details, dict):
        detail = " ".join(str(value) for value in details.values()).lower()
    token = f"{code} {reason} {detail}"
    return getattr(exc, "status", 0) == 409 or "idempotency_conflict" in token


def _note_fill(st, order):
    if not isinstance(order, dict):
        return
    if order.get("status") == "filled":
        st["base_filled"] = True
        return
    try:
        filled = _dec(order.get("filled_qty"), Decimal("0"))
    except (InvalidOperation, ValueError):
        filled = Decimal("0")
    if filled is not None and filled > 0:
        st["base_filled"] = True


def _resolve(st, venue, clock, sleep, save):
    if not st.get("order_id"):
        try:
            answer = venue.submit(st["pending"])
        except Refused as exc:
            if not _conflict(exc):
                raise
            pending = st.get("pending") or {}
            cid = pending.get("client_order_id", "")
            found = venue.find(cid) if cid else None
            if not found or not found.get("id"):
                _log(st.get("slot", ""), "conflict_missing", cid=cid)
                save()
                return False
            st["order_id"] = found["id"]
            st["rejects"] = 0
            _log(st.get("slot", ""), "conflict", order_id=st["order_id"],
                 cid=cid)
            save()
        else:
            st["order_id"] = answer["order"]["id"]
            st["rejects"] = 0
            save()
    sleep(FILL_WAIT_S)
    _now(clock)
    order = venue.order(st["order_id"])
    if order.get("status") in _OPEN:
        try:
            venue.cancel(st["order_id"])
        except Refused as exc:
            if exc.status != 409:
                raise
        sleep(1)
        _now(clock)
        order = venue.order(st["order_id"])
    if order.get("status") in _TERMINAL:
        _note_fill(st, order)
        _clear_pending(st)
        save()
        return True
    return False


def _floor_qty(qty, increment):
    steps = (qty / increment).to_integral_value(rounding=ROUND_FLOOR)
    return steps * increment


def _risk_check(st, venue, bid, now, save, acct=None):
    phase = st.get("phase")
    if (phase in ("BUY", "HOLD") and st.get("base_filled")
            and bid is not None and bid >= SELL_MIN_BID):
        st["phase"] = "SELL"
        st["sell_reason"] = "profit_lock"
        _log(st.get("slot", ""), "profit_lock", bid=str(bid))
        save()
        return True
    if phase not in ("BUY", "HOLD"):
        return False
    if acct is None:
        acct = venue.account()
    if not isinstance(acct, dict):
        return False
    equity = _dec(acct.get("equity"), None)
    if equity is None:
        return False
    today = now.date().isoformat()
    changed = False
    if st.get("day_date") != today or not st.get("day_start_equity"):
        st["day_date"] = today
        st["day_start_equity"] = str(equity)
        changed = True
    band = st.get("band") or BANDS.get(st.get("slot"))
    low = None
    if isinstance(band, (list, tuple)) and len(band) >= 2:
        low = _dec(band[0], None)
    volatile = low is not None and low < _VOLATILE_LOW
    start = _dec(st.get("day_start_equity"), equity)
    skip = st.get("slot") in BREAKER_SKIP_SLOTS
    if volatile and not skip and st.get("base_filled") and start > 0:
        delta = (equity - start) / start
        if delta >= HARVEST_GAIN:
            st["phase"] = "SELL"
            st["sell_reason"] = "harvest"
            _log(st.get("slot", ""), "harvest", gain=str(delta))
            save()
            return True
        if delta <= -BREAKER_LOSS:
            st["phase"] = "SELL"
            st["sell_reason"] = "circuit_breaker"
            _log(st.get("slot", ""), "circuit_breaker", loss=str(delta))
            save()
            return True
    if changed:
        save()
    return False


def _buy(st, venue, book, now, clock, sleep, save):
    acct = venue.account()
    cash = _dec(acct.get("cash"), Decimal("0")) if isinstance(acct, dict) \
        else Decimal("0")
    equity = _dec(acct.get("equity"), Decimal("0")) \
        if isinstance(acct, dict) else Decimal("0")
    left = cash - RESERVE * equity
    if left < Decimal(LEFT_MIN):
        _to_hold(st, now)
        save()
        return
    levels = _usable(book)
    if levels is None:
        return
    _, asks, bid, ask = levels
    if _risk_check(st, venue, bid, now, save, acct=acct):
        return
    cost = rules.all_in_cost(ask)
    c0 = st.get("c0")
    if not c0:
        c0 = st["c0"] = str(cost)
        save()
    c0 = _dec(c0)
    if cost < c0 - NEWS_DROP:
        symbol = str(st.get("symbol") or "")
        pos = _find_position(venue.positions(), symbol)
        if not st.get("base_filled") and pos is None:
            keep = list(st.get("themes") or [])
            current = st.get("theme")
            if current and current not in keep:
                keep.append(current)
            _log(st.get("slot", ""), "news_free", symbol=symbol)
            _clear_contract(st)
            st["themes"] = keep
            save()
            return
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
        if since is not None and (
                now - since).total_seconds() >= PAUSE_MAX_S:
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
    usd = rules.clip_usd(near, left)
    if ask - bid > STAGE_SPREAD:
        usd = usd * STAGE_SCALE
    qty = rules.clip_qty(usd, limit)
    if st.get("hard_cap") not in (None, ""):
        cap = _dec(st.get("hard_cap"))
        if cap is not None:
            qty = min(qty, cap)
        st["hard_cap"] = ""
    qinc = _dec(inst.get("qty_increment"), Decimal("0.01"))
    if qinc is None or qinc <= 0:
        qinc = Decimal("0.01")
    qty = _floor_qty(qty, qinc)
    min_qty = _dec(inst.get("min_qty"), Decimal("0.01"))
    if min_qty is None or min_qty <= 0:
        min_qty = Decimal("0.01")
    if qty <= 0 or qty < min_qty:
        st["wait_until"] = _iso(now + timedelta(seconds=REJECT_WAIT_S))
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
    _resolve(st, venue, clock, sleep, save)


def _clear_contract(st):
    for name in ("symbol", "token", "slug", "theme", "end", "inc", "c0",
                 "paused_since", "wait_until", "hard_cap", "note",
                 "game_start", "last_hold_poll"):
        st[name] = ""
    st.update(phase="FREE", band=None, pending=None, order_id="",
              rejects=0, gone=0, base_filled=False, sell_reason=None)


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
    limit = steps * inc
    if limit > cap:
        limit = cap
    if limit < inc:
        limit = inc
    return limit


def _finish_sell(st, now, save):
    reason = st.get("sell_reason")
    if reason in ("harvest", "circuit_breaker"):
        st["cooldown_date"] = now.date().isoformat()
    _log(st.get("slot", ""), "free", reason=reason or "sold")
    _clear_contract(st)
    save()


def recover(st, venue, rows):
    """Align state with the venue after a restart; leave pending for step."""
    st["n"] = max(int(st.get("n") or 0),
                  int(venue.max_n(st.get("commit8", "")) or 0))
    if st.get("phase") != "FREE" or st.get("pending"):
        return st
    for pos in venue.positions() or []:
        if pos.get("asset_class") != "prediction":
            continue
        qty = _dec(pos.get("qty"), Decimal("0"))
        symbol = str(pos.get("symbol") or "")
        if not symbol or qty is None or qty == 0:
            continue
        st["phase"], st["symbol"], st["gone"] = "HOLD", symbol, 0
        st["base_filled"] = True
        low, high = BANDS.get(st.get("slot"), (None, None))
        if low is not None and high is not None:
            st["band"] = [str(low), str(high)]
        inst = venue.instrument(symbol) or {}
        raw_inc = inst.get("price_increment")
        if raw_inc not in (None, ""):
            st["inc"] = str(raw_inc)
        for row in rows or []:
            if getattr(row, "symbol", None) != symbol:
                continue
            st["token"] = getattr(row, "token", "") or ""
            st["slug"] = getattr(row, "slug", "") or ""
            st["theme"] = theme_name = getattr(row, "theme", "") or ""
            end = getattr(row, "end", "")
            st["end"] = _iso(end) if isinstance(end, datetime) else end
            gs = getattr(row, "game_start", None)
            st["game_start"] = _iso(gs) if isinstance(gs, datetime) \
                else (gs or "")
            themes = st.setdefault("themes", [])
            if theme_name and theme_name not in themes:
                themes.append(theme_name)
            break
        break
    return st


def _hold(st, venue, book, now, save):
    last = _dt(st.get("last_hold_poll"))
    if last is not None and (now - last).total_seconds() < HOLD_POLL_S:
        return
    levels = _usable(book)
    bid = levels[2] if levels is not None else None
    if _risk_check(st, venue, bid, now, save):
        return
    pos = _find_position(venue.positions(), str(st.get("symbol") or ""))
    st["last_hold_poll"] = _iso(now)
    if pos is None:
        st["gone"] = int(st.get("gone") or 0) + 1
        if st["gone"] >= 2:
            _log(st.get("slot", ""), "free", reason="settled")
            _clear_contract(st)
            save()
            return
    else:
        st["gone"] = 0
    st["wait_until"] = _iso(now + timedelta(seconds=HOLD_POLL_S))
    save()


def _sell(st, venue, book, now, clock, sleep, save):
    symbol = str(st.get("symbol") or "")
    pos = _find_position(venue.positions(), symbol)
    if pos is None:
        _finish_sell(st, now, save)
        return
    raw_qty = pos.get("qty")
    try:
        pos_qty = _dec(raw_qty, Decimal("0"))
    except (InvalidOperation, ValueError):
        pos_qty = Decimal("0")
    if pos_qty is None or pos_qty <= 0:
        _finish_sell(st, now, save)
        return
    levels = _usable(book)
    if levels is None:
        return
    _, _, bid, _ = levels
    reason = st.get("sell_reason") or "roll"
    if reason in ("roll", "profit_lock"):
        if bid < SELL_MIN_BID:
            return
        raw = max(SELL_FLOOR, bid - SELL_PAD)
    elif reason == "circuit_breaker":
        raw = bid - LIMIT_PAD
    else:
        raw = bid - SELL_PAD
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
    limit = _sell_limit(raw, inc)
    if pos_qty <= Decimal(SELL_MAX_QTY):
        qty_str = raw_qty if isinstance(raw_qty, str) else str(raw_qty)
    else:
        qty_str = str(Decimal(SELL_MAX_QTY).quantize(Decimal("0.01")))
    if Decimal(qty_str) <= 0:
        return
    n = int(st.get("n") or 0) + 1
    st["n"] = n
    st["pending"] = {
        "client_order_id": f"mf1.{st.get('commit8', '')}.{n}",
        "symbol": symbol, "asset_class": "prediction", "side": "sell",
        "type": "limit", "qty": qty_str, "limit_price": str(limit),
        "time_in_force": "gtc",
    }
    save()
    _resolve(st, venue, clock, sleep, save)


def _refuse(st, venue, exc, now, save):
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
    if _conflict(exc):
        pending = st.get("pending") or {}
        cid = pending.get("client_order_id", "") if isinstance(
            pending, dict) else ""
        try:
            found = venue.find(cid) if cid else None
        except Refused as other:
            _log(slot, "conflict_lookup", status=getattr(other, "status", 0))
            st["wait_until"] = _iso(now + _ONE_TICK)
            save()
            return
        if found and found.get("id"):
            st["order_id"] = found["id"]
            st["rejects"] = 0
            _log(slot, "conflict", order_id=st["order_id"], cid=cid)
        else:
            _log(slot, "conflict_missing", cid=cid)
        save()
        return
    if "volume_cap" in token:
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
    if status in (400, 422) or code == "invalid_request":
        _clear_pending(st)
        st["rejects"] = int(st.get("rejects") or 0) + 1
        _log(slot, "refused", status=status, code=code, reason=reason,
             rejects=st["rejects"])
        if st["rejects"] >= REJECT_MAX:
            _to_hold(st, now)
        else:
            st["wait_until"] = _iso(now + timedelta(seconds=REJECT_WAIT_S))
        save()
        return
    _log(slot, "refused", status=status, code=code, reason=reason)
    st["wait_until"] = _iso(now + _ONE_TICK)
    save()


def _run(st, venue, book, clock, sleep, save):
    now = _now(clock)
    slot = st.get("slot", "")
    if _stop_active(slot):
        order_id = st.get("order_id")
        if order_id:
            try:
                venue.cancel(order_id)
            except Refused:
                pass
        return
    if st.get("phase") == "HALT":
        return
    if now >= ALL_STOP:
        order_id = st.get("order_id")
        if order_id:
            try:
                venue.cancel(order_id)
            except Refused as exc:
                if exc.status != 409:
                    _log(slot, "cancel_refused", status=exc.status)
        if st.get("pending") or order_id:
            _clear_pending(st)
            save()
        return
    wait = _dt(st.get("wait_until"))
    if wait is not None and now < wait:
        return
    if st.get("pending"):
        pending = st.get("pending") or {}
        unsent_buy = (pending.get("side") == "buy"
                      and not st.get("order_id"))
        gs_pending = _dt(st.get("game_start"))
        game_cut = gs_pending is not None and now >= gs_pending - _GAME_MARGIN
        if unsent_buy and (now >= ROLL_BUY_END or game_cut):
            _clear_pending(st)
            _to_hold(st, now)
            _log(slot, "buy_cutoff" if game_cut else "roll_buy_end")
            save()
            return
        _resolve(st, venue, clock, sleep, save)
        return
    phase = st.get("phase")
    if phase == "BUY":
        if st.get("cooldown_date") == now.date().isoformat():
            return
        if now >= ROLL_BUY_END:
            _to_hold(st, now)
            _log(slot, "roll_buy_end")
            save()
            return
        gs = _dt(st.get("game_start"))
        if gs is not None and now >= gs - _GAME_MARGIN:
            _to_hold(st, now)
            _log(slot, "game_start")
            save()
            return
        _buy(st, venue, book, now, clock, sleep, save)
    elif phase == "HOLD":
        _hold(st, venue, book, now, save)
    elif phase == "SELL":
        _sell(st, venue, book, now, clock, sleep, save)


def step(st, venue, book, clock, sleep, save):
    """Advance one slot by one action using a callable UTC clock."""
    try:
        _run(st, venue, book, clock, sleep, save)
    except Refused as exc:
        _refuse(st, venue, exc, _now(clock), save)
    except net.Down as exc:
        now = _now(clock)
        st["wait_until"] = _iso(now + _ONE_TICK)
        _log(st.get("slot", ""), "down", error=str(exc))
        save()
