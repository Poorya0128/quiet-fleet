"""Contract discovery and Polymarket order books."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, unquote, urlencode, urlsplit

from . import net, rules

PREDICTED = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB_BOOKS = "https://clob.polymarket.com/books"
ASSET_LIMIT = 500
MARKET_CHUNK = 50
BOOK_CHUNK = 50


def _as_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, list):
        return value
    return None


def parse_time(value):
    """Parse an ISO-like timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def parse_outcomes(value):
    """Return Gamma outcomes whether sent as JSON text or as a list."""
    return _as_list(value)


def _token_list(gamma):
    key = "positionIds" if gamma.get("version") == "v2" else "clobTokenIds"
    ids = _as_list(gamma.get(key))
    if not isinstance(ids, list) or not ids:
        return None
    if not all(isinstance(item, str) and item for item in ids):
        return None
    return ids


def token_ids(gamma):
    """Return (yes_token, no_token) for a Gamma market, or None."""
    ids = _token_list(gamma)
    if ids is None or len(ids) < 2:
        return None
    return ids[0], ids[1]


def outcome_map(gamma):
    """Map lower-case Gamma outcome labels to token ids by index."""
    outcomes = parse_outcomes(gamma.get("outcomes"))
    ids = _token_list(gamma)
    if outcomes is None or ids is None or len(outcomes) != len(ids):
        return None
    mapping = {}
    for label, token in zip(outcomes, ids):
        if not isinstance(label, str) or not label.strip():
            return None
        mapping[label.strip().lower()] = token
    return mapping or None


def event_slug(gamma):
    """Return the first Gamma event slug when it is a non-empty string."""
    events = gamma.get("events")
    if isinstance(events, list) and events and isinstance(events[0], dict):
        slug = events[0].get("slug")
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    return ""


def gamma_slug(url):
    """Return the last non-empty path part of a market url, or None."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = [part for part in urlsplit(url.strip()).path.split("/") if part]
    if not parts:
        return None
    return unquote(parts[-1])


def end_times(gamma):
    """Return (end, game_start) in aware UTC, or None if no end is known."""
    raw_start = gamma.get("gameStartTime")
    raw_end = gamma.get("endDate")
    game_start = None
    if raw_start not in (None, ""):
        game_start = parse_time(raw_start)
        if game_start is None:
            return None
    end = parse_time(raw_end) if raw_end not in (None, "") else None
    if end is None:
        if game_start is None:
            return None
        end = game_start + timedelta(hours=4)
    return end, game_start


def _levels(raw):
    levels = []
    if not isinstance(raw, list):
        return levels
    for level in raw:
        if isinstance(level, dict):
            price, size = level.get("price"), level.get("size")
        elif isinstance(level, (list, tuple)) and len(level) >= 2:
            price, size = level[0], level[1]
        else:
            continue
        if price is None or size is None:
            continue
        try:
            levels.append((Decimal(str(price)), Decimal(str(size))))
        except (InvalidOperation, ValueError):
            continue
    return levels


def parse_books(payload):
    """Convert a CLOB /books answer into token -> (bids, asks), best first."""
    result = {}
    if not isinstance(payload, list):
        return result
    for book in payload:
        if not isinstance(book, dict):
            continue
        token = book.get("asset_id") or book.get("token_id")
        if not isinstance(token, str) or not token:
            continue
        bids = _levels(book.get("bids"))
        asks = _levels(book.get("asks"))
        bids.sort(key=lambda pair: pair[0], reverse=True)
        asks.sort(key=lambda pair: pair[0])
        result[token] = (bids, asks)
    return result


def _chunks(seq, size):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def books(tokens):
    """Fetch CLOB books for tokens in chunks of at most 50, best first."""
    unique = list(dict.fromkeys(tokens))
    result = {}
    for batch in _chunks(unique, BOOK_CHUNK):
        body = [{"token_id": token} for token in batch]
        status, payload = net.call("POST", CLOB_BOOKS, body=body)
        if not (200 <= status < 300):
            raise net.Down(f"books HTTP {status}")
        result.update(parse_books(payload))
    return result


def _get(url):
    status, payload = net.call("GET", url)
    if not (200 <= status < 300):
        raise net.Down(f"GET {url} -> HTTP {status}")
    return payload


def _listed_assets():
    """Read every /v1/assets prediction page and keep listed assets."""
    assets = []
    cursor = None
    seen = set()
    while True:
        params = [("class", "prediction"), ("limit", ASSET_LIMIT)]
        if cursor:
            params.append(("cursor", cursor))
        page = _get(f"{PREDICTED}/v1/assets?{urlencode(params)}")
        items = page.get("items", []) if isinstance(page, dict) else []
        if isinstance(items, list):
            for asset in items:
                if isinstance(asset, dict) and asset.get("listed") is True:
                    assets.append(asset)
        if not isinstance(page, dict) or not page.get("has_more"):
            break
        cursor = page.get("next_cursor") or page.get("cursor")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    return assets


def _asset_symbols(assets):
    symbols = []
    seen = set()
    for asset in assets:
        for symbol in asset.get("symbols") or []:
            if isinstance(symbol, str) and symbol and symbol not in seen:
                seen.add(symbol)
                symbols.append(symbol)
    return symbols


def _market_records(symbols):
    records = []
    for batch in _chunks(symbols, MARKET_CHUNK):
        url = f"{PREDICTED}/v1/markets?symbols={','.join(batch)}"
        payload = _get(url)
        if isinstance(payload, dict):
            items = payload.get("items", [])
        else:
            items = payload
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            link = item.get("url")
            if isinstance(link, str) and link.strip():
                records.append(item)
    return records


def _group_markets(records):
    groups = {}
    for record in records:
        slug = gamma_slug(record.get("url"))
        if slug:
            groups.setdefault(slug, []).append(record)
    return groups


def _side_symbols(records):
    sides = {}
    for record in records:
        symbol = record.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        upper = symbol.upper()
        if "_YES." in upper and "YES" not in sides:
            sides["YES"] = symbol
        elif "_NO." in upper and "NO" not in sides:
            sides["NO"] = symbol
    return sides


def _question(records):
    for record in records:
        question = record.get("question")
        if isinstance(question, str) and question.strip():
            return question
    return ""


def _gamma(slug):
    payload = _get(f"{GAMMA}?slug={quote(slug, safe='')}")
    if isinstance(payload, list):
        return payload[0] if payload and isinstance(payload[0], dict) else None
    return payload if isinstance(payload, dict) else None


def _gamma_candidate(gamma):
    if gamma.get("closed") is not False:
        return None
    if gamma.get("acceptingOrders") is not True:
        return None
    mapping = outcome_map(gamma)
    times = end_times(gamma)
    if mapping is None or times is None:
        return None
    return mapping, times


def _record_side(record, mapping):
    label = record.get("outcome")
    if isinstance(label, str) and label.strip():
        return label.strip().upper(), mapping.get(label.strip().lower())
    symbol = str(record.get("symbol") or "").upper()
    for side in ("YES", "NO"):
        if f"_{side}." in symbol:
            return side, mapping.get(side.lower())
    return "", None


def _fetch_gamma(slug):
    try:
        return slug, _gamma(slug)
    except net.Down:
        return slug, None


def scan(now):
    """Discover every usable market side with a live book as rules.Row."""
    records = _market_records(_asset_symbols(_listed_assets()))
    groups = _group_markets(records)
    slugs = list(groups)
    gammas = {}
    if slugs:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for slug, gamma in pool.map(_fetch_gamma, slugs):
                gammas[slug] = gamma
    candidates = []
    for slug in slugs:
        gamma = gammas.get(slug)
        checked = _gamma_candidate(gamma) if gamma else None
        if checked is None:
            continue
        mapping, (end, game_start) = checked
        ev_slug = event_slug(gamma)
        theme_name = rules.theme(slug, ev_slug)
        question = _question(groups[slug])
        for record in groups[slug]:
            side, token = _record_side(record, mapping)
            symbol = record.get("symbol")
            if not side or not token:
                continue
            if not isinstance(symbol, str) or not symbol:
                continue
            candidates.append(
                (slug, question, theme_name, ev_slug, side, symbol,
                 token, end, game_start)
            )
    tokens = list(dict.fromkeys(candidate[6] for candidate in candidates))
    book_map = books(tokens) if tokens else {}
    rows = []
    for (slug, question, theme_name, ev_slug, side, symbol,
         token, end, start) in candidates:
        bids, asks = book_map.get(token, ((), ()))
        if not bids or not asks:
            continue
        bid, ask = bids[0][0], asks[0][0]
        if ask <= bid:
            continue
        rows.append(
            rules.Row(
                slug=slug, symbol=symbol, side=side, question=question,
                token=token, end=end, game_start=start,
                bid=bid, ask=ask, asks=list(asks), theme=theme_name,
                event_slug=ev_slug,
            )
        )
    return rows
