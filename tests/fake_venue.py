"""Offline in-memory venue for engine and simulation tests."""

import re
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from bot.net import Down
from bot.venue import Refused


class Crash(Exception):
    """Simulated process crash before or after a venue effect."""


def _s(value):
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _d(value):
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _levels(pairs):
    out = []
    for price, size in pairs or []:
        level_price, level_size = _d(price), _d(size)
        if level_size > 0:
            out.append([level_price, level_size])
    return out


class FakeVenue:
    """Hold cash, positions, orders and a two-sided book in memory.

    book_levels is a sequence of (offset_from_ask, size) pairs around
    bid/ask; explicit bids/asks lists override it. crash_before_submit
    raises Crash before recording a new order; crash_after_accept records
    and fills it, then raises Crash. hook(method, stage) runs before and
    after every call. Fault injection uses rng with fault_rate and
    post_accept_share, raising Down before or after recording an order.
    """

    def __init__(self, cash="100000", book_levels=None, rng=None,
                 fault_rate=0.0, post_accept_share=0.5, max_qty_cap=None,
                 disputed=False, *, bid="0.88", ask="0.885", levels=None,
                 bids=None, asks=None, position=None, instrument=None,
                 hook=None):
        self.cash = _d(cash)
        self.starting_cash = self.cash
        self.base_bid = _d(bid)
        self.base_ask = _d(ask)
        self.hook = hook
        self.rng = rng
        self.fault_rate = float(fault_rate)
        self.post_accept_share = float(post_accept_share)
        self.max_qty_cap = (
            None if max_qty_cap is None else _d(max_qty_cap)
        )
        self.disputed = bool(disputed)
        self.crash_before_submit = 0
        self.crash_after_accept = 0
        self._seq = 0
        self.orders = {}
        self.by_cid = {}
        self.fills = []
        self.calls = []
        self.submitted_bodies = []
        self.submit_count = 0
        self.instruments = {}
        self.instrument_overrides = dict(instrument or {})
        self.positions_data = {}
        if levels is not None and book_levels is None:
            book_levels = levels
        if bids is None or asks is None:
            if book_levels is None:
                book_levels = [("0", "10000000")]
            if asks is None:
                asks = [(self.base_ask + _d(off), size)
                        for off, size in book_levels]
            if bids is None:
                bids = [(self.base_bid - _d(off), size)
                        for off, size in book_levels]
        self.asks = sorted(_levels(asks), key=lambda level: level[0])
        self.bids = sorted(_levels(bids), key=lambda level: -level[0])
        if position:
            items = position if isinstance(position, list) else [position]
            for item in items:
                self.add_position(**item)

    def _begin(self, method):
        self.calls.append(method)
        if self.hook is not None:
            self.hook(method, "before")

    def _end(self, method):
        if self.hook is not None:
            self.hook(method, "after")

    def book(self):
        """Return the live (bids, asks) book passed to engine.step."""
        return self.bids, self.asks

    def set_book(self, bids=None, asks=None):
        if bids is not None:
            self.bids = sorted(_levels(bids), key=lambda level: -level[0])
        if asks is not None:
            self.asks = sorted(_levels(asks), key=lambda level: level[0])

    def add_position(self, symbol, qty, asset_class="prediction",
                     avg_cost=None):
        raw = qty if isinstance(qty, str) else _s(qty)
        cost = avg_cost
        if cost is None:
            cost = self.bids[0][0] if self.bids else self.base_bid
        self.positions_data[symbol] = {
            "symbol": symbol,
            "asset_class": asset_class,
            "qty": raw,
            "avg_cost": _s(cost),
        }

    def _held(self, symbol):
        pos = self.positions_data.get(symbol)
        if pos is None:
            return Decimal("0")
        return _d(pos.get("qty", "0"))

    def equity(self):
        total = self.cash
        for pos in self.positions_data.values():
            qty = _d(pos.get("qty", "0"))
            if qty > 0:
                mark = self.bids[0][0] if self.bids else self.base_bid
                total += qty * mark
        return total

    def account(self):
        self._begin("account")
        payload = {
            "cash": _s(self.cash),
            "equity": _s(self.equity()),
            "buying_power": _s(self.cash),
            "currency": "USD",
        }
        self._end("account")
        return payload

    def positions(self):
        self._begin("positions")
        items = [dict(pos) for pos in self.positions_data.values()
                 if _d(pos.get("qty", "0")) > 0]
        self._end("positions")
        return items

    def set_instrument(self, symbol, **fields):
        self.instruments.setdefault(symbol, {}).update(fields)

    def instrument(self, symbol):
        self._begin("instrument")
        data = {
            "symbol": symbol,
            "asset_class": "prediction",
            "min_qty": "0.01",
            "price_increment": "0.001",
            "qty_increment": "0.01",
            "tradable": True,
            "resolution_status": "open",
            "status": "active",
        }
        data.update(self.instrument_overrides)
        data.update(self.instruments.get(symbol, {}))
        self._end("instrument")
        return data

    def _validate(self, body):
        if body.get("asset_class") != "prediction":
            raise AssertionError("non-prediction order")
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise AssertionError("side must be buy or sell")
        if body.get("type") != "limit":
            raise AssertionError("type must be limit")
        if not isinstance(body.get("qty"), str) or not isinstance(
                body.get("limit_price"), str):
            raise AssertionError("qty and limit_price must be strings")
        try:
            qty, limit = _d(body["qty"]), _d(body["limit_price"])
        except (KeyError, InvalidOperation, ValueError):
            raise AssertionError("bad qty or limit_price") from None
        if qty <= 0 or limit <= 0 or limit >= 1:
            raise AssertionError("qty or limit out of range")
        if side == "buy":
            if qty * limit > self.cash:
                raise AssertionError("overspend")
            if qty * limit > Decimal("0.25") * self.equity():
                raise AssertionError("buy over 25% of equity")
        elif qty > self._held(body.get("symbol")):
            raise AssertionError("oversell")

    def _apply_fill(self, body, filled, notional):
        symbol = body.get("symbol", "")
        if body["side"] == "buy":
            self.cash -= notional
            pos = self.positions_data.get(symbol)
            if pos is None or _d(pos.get("qty", "0")) <= 0:
                self.positions_data[symbol] = {
                    "symbol": symbol,
                    "asset_class": "prediction",
                    "qty": _s(filled),
                    "avg_cost": _s(notional / filled),
                }
                return
            old = _d(pos["qty"])
            old_cost = _d(pos.get("avg_cost", "0")) * old
            new_qty = old + filled
            pos["qty"] = _s(new_qty)
            pos["avg_cost"] = _s((old_cost + notional) / new_qty)
            return
        self.cash += notional
        pos = self.positions_data.get(symbol)
        if pos is not None:
            left = _d(pos["qty"]) - filled
            if left <= 0:
                self.positions_data.pop(symbol, None)
            else:
                pos["qty"] = _s(left)

    def _new_order(self, body):
        self._seq += 1
        stamp = _stamp()
        order = {
            "id": f"ord-{self._seq}",
            "client_order_id": body["client_order_id"],
            "agent_id": "fake",
            "symbol": body.get("symbol", ""),
            "asset_class": "prediction",
            "side": body["side"],
            "type": "limit",
            "time_in_force": body.get("time_in_force", "gtc"),
            "qty": body["qty"],
            "limit_price": body["limit_price"],
            "status": "accepted",
            "filled_qty": "0",
            "avg_fill_price": None,
            "fees": "0",
            "seq": self._seq,
            "accepted_at": stamp,
            "updated_at": stamp,
        }
        remaining = _d(body["qty"])
        limit = _d(body["limit_price"])
        side = body["side"]
        levels = self.asks if side == "buy" else self.bids
        filled = notional = Decimal("0")
        while remaining > 0 and levels:
            price, size = levels[0][0], levels[0][1]
            if side == "buy" and price > limit:
                break
            if side == "sell" and price < limit:
                break
            take = min(remaining, size)
            remaining -= take
            filled += take
            notional += take * price
            levels[0][1] = size - take
            if levels[0][1] <= 0:
                levels.pop(0)
            self.fills.append({
                "order_id": order["id"], "symbol": order["symbol"],
                "side": side, "qty": _s(take), "price": _s(price),
            })
        if filled > 0:
            self._apply_fill(body, filled, notional)
            order["filled_qty"] = _s(filled)
            order["avg_fill_price"] = _s(notional / filled)
            if remaining == 0:
                order["status"] = "filled"
            else:
                order["status"] = "partially_filled"
        self.orders[order["id"]] = order
        return order

    def seed_order(self, body, status="cancelled"):
        self._seq += 1
        stamp = _stamp()
        order = {
            "id": f"ord-{self._seq}",
            "client_order_id": body["client_order_id"],
            "agent_id": "fake",
            "symbol": body.get("symbol", ""),
            "asset_class": "prediction",
            "side": body["side"],
            "type": "limit",
            "time_in_force": "gtc",
            "qty": body["qty"],
            "limit_price": body["limit_price"],
            "status": status,
            "filled_qty": "0",
            "avg_fill_price": None,
            "fees": "0",
            "seq": self._seq,
            "accepted_at": stamp,
            "updated_at": stamp,
        }
        self.orders[order["id"]] = order
        cid = body["client_order_id"]
        answer = {
            "order": order,
            "receipt": {"order_id": order["id"], "client_order_id": cid,
                        "seq": order["seq"]},
        }
        self.by_cid[cid] = {
            "body": deepcopy(body), "order": order, "answer": answer,
        }
        return order

    def _roll_fault(self):
        if self.rng is None or self.fault_rate <= 0:
            return None
        if self.rng.random() >= self.fault_rate:
            return None
        if self.rng.random() < self.post_accept_share:
            return "post"
        return "pre"

    def _check_refusals(self, body):
        if self.disputed:
            details = {"reason": "market_disputed"}
            raise Refused(422, "order_refused", "market_disputed", details)
        if self.max_qty_cap is None or body.get("side") != "buy":
            return
        if _d(body["qty"]) > self.max_qty_cap:
            details = {
                "reason": "volume_cap",
                "max_qty": _s(self.max_qty_cap),
            }
            raise Refused(422, "order_refused", "volume_cap", details)

    def submit(self, body):
        self._begin("submit")
        if self.crash_before_submit > 0:
            self.crash_before_submit -= 1
            raise Crash("crash before submit")
        self.submitted_bodies.append(deepcopy(body))
        self.submit_count += 1
        cid = body.get("client_order_id")
        if not isinstance(cid, str) or not cid:
            raise AssertionError("client_order_id required")
        existing = self.by_cid.get(cid)
        if existing is not None:
            if existing["body"] != body:
                raise AssertionError("same client_order_id, different body")
            self._end("submit")
            return deepcopy(existing["answer"])
        self._validate(body)
        self._check_refusals(body)
        fault = self._roll_fault()
        if fault == "pre":
            self._end("submit")
            raise Down("fake pre-accept fault")
        body_copy = deepcopy(body)
        order = self._new_order(body_copy)
        answer = {
            "order": order,
            "receipt": {"order_id": order["id"], "client_order_id": cid,
                        "seq": order["seq"]},
        }
        self.by_cid[cid] = {
            "body": body_copy, "order": order, "answer": answer,
        }
        self._end("submit")
        if self.crash_after_accept > 0:
            self.crash_after_accept -= 1
            raise Crash("crash after accept")
        if fault == "post":
            raise Down("fake post-accept fault")
        return deepcopy(answer)

    def order(self, oid):
        self._begin("order")
        order = self.orders.get(oid)
        if order is None:
            raise Refused(404, "not_found", "order not found", {})
        self._end("order")
        return deepcopy(order)

    def find(self, cid):
        self._begin("find")
        rec = self.by_cid.get(cid)
        found = None
        if rec is not None:
            current = self.orders.get(rec["order"]["id"], rec["order"])
            found = deepcopy(current)
        self._end("find")
        return found

    def cancel(self, oid):
        self._begin("cancel")
        order = self.orders.get(oid)
        if order is None:
            raise Refused(404, "not_found", "order not found", {})
        if order["status"] in ("filled", "cancelled", "rejected",
                               "expired"):
            raise Refused(409, "order_not_open", "order is not open", {})
        order["status"] = "cancelled"
        order["updated_at"] = _stamp()
        self._end("cancel")
        return deepcopy(order)

    def max_n(self, commit8):
        self._begin("max_n")
        pattern = re.compile(rf"mf1\.{re.escape(commit8)}\.(\d+)")
        best = 0
        for order in self.orders.values():
            match = pattern.fullmatch(order["client_order_id"])
            if match:
                best = max(best, int(match.group(1)))
        self._end("max_n")
        return best
