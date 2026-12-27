"""Pure trading rules for choosing contracts and sizing orders."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from .const import (
    BASE_END_MAX,
    BANDS,
    CLIP_MAX,
    CLIP_MIN,
    COST_PAD,
    DEPTH_MIN,
    FEE,
    LIMIT_PAD,
    ROLL_END_MAX,
    S5_END_MAX,
    SPREAD_MAX,
)

_YES_RE = re.compile(r"continue|remain|still")
_NONE_RE = re.compile(r"\bend of\b|\bvs\b|o/u|win the|meeting")
_NO_RE = re.compile(
    r"\bby\b|\bbefore\b|\bin 2026\b|\bin december\b|\bthis year\b|\bout\b"
)
_THEME_RES = (
    (re.compile(r"cuba|canel"), "cuba"),
    (re.compile(r"iran|hormuz"), "iran"),
    (re.compile(r"export-control|ai-chip"), "chip"),
    (re.compile(r"bitcoin"), "btc"),
    (re.compile(r"best-ai"), "ai"),
)

_TARGET_COST = Decimal("0.70")
_ROLL_DATE = date(2027, 1, 2)
_GAME_MARGIN = timedelta(minutes=10)
_BASE_MARGIN = timedelta(hours=12)
_S5_NEAR = timedelta(minutes=30)
_S5_FAR = timedelta(hours=36)
_ROLL_NEAR = timedelta(minutes=30)


@dataclass(frozen=True)
class Row:
    slug: str
    symbol: str
    side: str
    question: str
    token: str
    end: datetime
    game_start: datetime | None
    bid: Decimal
    ask: Decimal
    asks: list
    theme: str


def quiet_side(question: str) -> str | None:
    text = question.lower()
    if _YES_RE.search(text):
        return "YES"
    if _NONE_RE.search(text):
        return None
    if _NO_RE.search(text):
        return "NO"
    return None


def theme(slug: str) -> str:
    text = slug.lower()
    for pattern, name in _THEME_RES:
        if pattern.search(text):
            return name
    return slug


def all_in_cost(ask: Decimal) -> Decimal:
    x = ask + COST_PAD
    return x + FEE * x * (Decimal("1") - x)


def limit_price(ask: Decimal, inc: Decimal) -> Decimal:
    raw = ask + LIMIT_PAD
    steps = (raw / inc).to_integral_value(rounding=ROUND_FLOOR)
    rounded = steps * inc
    cap = Decimal("1") - inc
    return min(rounded, cap)


def _decimal(value: Decimal | str | int | float) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _levels(asks: list):
    for level in asks:
        if isinstance(level, dict):
            yield _decimal(level["price"]), _decimal(level["size"])
        else:
            price, size = level
            yield _decimal(price), _decimal(size)


def _ask_total(asks: list) -> Decimal:
    total = Decimal("0")
    for price, size in _levels(asks):
        total += price * size
    return total


def near_usd(asks: list, ask: Decimal) -> Decimal:
    cap = ask + LIMIT_PAD
    total = Decimal("0")
    for price, size in _levels(asks):
        if price <= cap:
            total += price * size
    return total


def clip_usd(near: Decimal, left: Decimal) -> Decimal:
    floor_usd = Decimal(CLIP_MIN)
    cap_usd = Decimal(CLIP_MAX)
    return min(cap_usd, max(floor_usd, near), left)


def clip_qty(usd: Decimal, limit: Decimal) -> Decimal:
    unit = limit + FEE * limit * (Decimal("1") - limit)
    raw = usd / unit * Decimal("100")
    whole = raw.to_integral_value(rounding=ROUND_FLOOR)
    return (whole / Decimal("100")).quantize(Decimal("0.01"))


def _row_end(row: Row) -> datetime:
    if row.game_start is not None:
        return row.game_start + timedelta(hours=4)
    return row.end


def pick(
    rows: list,
    slot: str,
    used: set,
    now: datetime,
    after: date | None,
) -> Row | None:
    if slot not in BANDS:
        raise ValueError(f"unknown slot: {slot}")
    low, high = BANDS[slot]
    base = slot in ("S1", "S2", "S3", "S4")
    best = None
    best_key = None
    for row in rows:
        if row.theme in used:
            continue
        cost = all_in_cost(row.ask)
        if cost < low:
            continue
        if base:
            if cost >= high:
                continue
        elif cost > high:
            continue
        if base and quiet_side(row.question) != row.side:
            continue
        if row.ask - row.bid > SPREAD_MAX:
            continue
        if _ask_total(row.asks) < Decimal(DEPTH_MIN):
            continue
        end = _row_end(row)
        if row.game_start is not None:
            if row.game_start - now < _GAME_MARGIN:
                continue
        if base:
            if end < now + _BASE_MARGIN or end > BASE_END_MAX:
                continue
        elif slot == "S5":
            if end < now + _S5_NEAR or end > now + _S5_FAR:
                continue
            if end > S5_END_MAX:
                continue
            if after is not None:
                after_date = after.date() if isinstance(after, datetime) else after
                if end.date() <= after_date:
                    continue
        else:
            if end.date() != _ROLL_DATE:
                continue
            if end < now + _ROLL_NEAR or end > ROLL_END_MAX:
                continue
        if base:
            key = (cost, row.symbol)
        else:
            key = (abs(cost - _TARGET_COST), row.symbol)
        if best_key is None or key < best_key:
            best_key = key
            best = row
    return best
