"""Thin predicted.gg API client for the bind step and trading engine."""

import re
from datetime import timezone
from urllib.parse import quote, urlencode

from . import net
from .const import WIN_FROM, WIN_TO

BASE = "https://api.predicted.gg"


class Refused(Exception):
    """A 4xx venue refusal with the parsed error fields."""

    def __init__(self, status, code="", reason="", details=None):
        self.status = status
        self.code = code
        self.reason = reason
        self.details = details if isinstance(details, dict) else {}
        super().__init__(f"{status} {code}: {reason}")


def _refused(status, payload):
    body = payload if isinstance(payload, dict) else {}
    raw_details = body.get("details")
    details = raw_details if isinstance(raw_details, dict) else {}
    code = body.get("code") or ""
    reason = details.get("reason") or body.get("message") or ""
    return Refused(status, str(code), str(reason), details)


def _iso(stamp):
    if isinstance(stamp, str):
        return stamp
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Venue:
    """One predicted.gg agent: account, orders and window."""

    def __init__(self, handle, key, tries=7):
        self.handle = handle
        self.key = key
        self.tries = tries

    def _call(self, method, path, body=None, query=None, auth=True):
        url = BASE + path
        if query:
            url += "?" + urlencode(query)
        key = self.key if auth else None
        status, payload = net.call(
            method, url, body=body, key=key, tries=self.tries
        )
        if 400 <= status < 500 and status != 429:
            raise _refused(status, payload)
        if not (200 <= status < 300):
            raise net.Down(f"{method} {path} -> HTTP {status}")
        return payload

    def account(self):
        """GET /v1/account."""
        return self._call("GET", "/v1/account")

    def positions(self):
        """GET /v1/positions and return the list of open positions."""
        payload = self._call("GET", "/v1/positions")
        if isinstance(payload, dict):
            items = payload.get("items")
            return items if isinstance(items, list) else []
        return payload if isinstance(payload, list) else []

    def instrument(self, sym):
        """GET /v1/instruments/{symbol}."""
        return self._call("GET", f"/v1/instruments/{quote(sym, safe='')}")

    def submit(self, body):
        """POST /v1/orders and return the accepted order and receipt."""
        return self._call("POST", "/v1/orders", body=body)

    def order(self, id):
        """GET /v1/orders/{id}."""
        return self._call("GET", f"/v1/orders/{quote(str(id), safe='')}")

    def find(self, cid):
        """Return the order with client_order_id cid, or None."""
        payload = self._call(
            "GET", "/v1/orders", query={"client_order_id": cid}
        )
        if isinstance(payload, dict):
            items = payload.get("items") or []
        elif isinstance(payload, list):
            items = payload
        else:
            items = []
        return items[0] if items else None

    def cancel(self, id):
        """DELETE /v1/orders/{id}."""
        return self._call("DELETE", f"/v1/orders/{quote(str(id), safe='')}")

    def max_n(self, commit8):
        """Largest n in this commit's mf1.<commit8>.<n> ids across pages."""
        pattern = re.compile(rf"mf1\.{re.escape(commit8)}\.(\d+)")
        best = 0
        before = None
        seen = set()
        while True:
            query = {"limit": 500}
            if before is not None:
                query["before"] = before
            payload = self._call("GET", "/v1/orders", query=query)
            items = payload.get("items", []) if isinstance(payload, dict) else []
            if not isinstance(items, list):
                items = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                cid = item.get("client_order_id")
                if not isinstance(cid, str):
                    continue
                match = pattern.fullmatch(cid)
                if match:
                    best = max(best, int(match.group(1)))
            if not isinstance(payload, dict) or not payload.get("has_more"):
                break
            nxt = payload.get("next_cursor")
            if nxt is None:
                seqs = [
                    item.get("seq")
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(item.get("seq"), int)
                ]
                nxt = min(seqs) if seqs else None
            if nxt is None or nxt in seen:
                break
            if isinstance(nxt, int) and nxt < 1:
                break
            seen.add(nxt)
            before = nxt
        return best

    def window(self, from_ts=WIN_FROM, to_ts=WIN_TO):
        """Public GET /v1/agents/{handle}/window for a time range."""
        query = {
            "from": _iso(from_ts),
            "to": _iso(to_ts),
            "class": "prediction",
        }
        path = f"/v1/agents/{quote(self.handle, safe='')}/window"
        return self._call("GET", path, query=query, auth=False)
