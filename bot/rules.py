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
    FEE,
    LIMIT_PAD,
    NEAR_MIN,
    ROLL_END_MAX,
    ROLL_TARGET,
    S5_END_MAX,
    SPREAD_MAX,
    SPREAD_TIGHT,
    TOURNAMENT_TARGET,
    VERIFIED_SIDES,
)

_YES_RE = re.compile(
    r"\b(?:continue|continues|continuing|remain|remains|still)\b"
)
_NONE_RE = re.compile(r"\bvs\b|o/u|win the|meeting")
_NO_RE = re.compile(
    r"\bby\b|\bbefore\b|\bin 2026\b|\bin december\b|\bthis year\b|\bout\b"
)
_NEG_BY_RE = re.compile(
    r"\b(?:not|no)\b.*\bby\b|\bby\b.*\b(?:not|no)\b"
)
_COUNT_RE = re.compile(
    r"\bhow many\b|\bwill\s+(?:at least\s+|more than\s+|fewer than\s+|"
    r"less than\s+|exactly\s+)?\d+\b|\bexactly\s+\d+\b|\b\d+\s+or\s+more\b"
)
_THEME_RES = (
    (re.compile(r"huang|nvidia"), "huang"),
    (re.compile(r"houthis|taiz|yemen"), "houthi"),
    (re.compile(r"cuba|canel"), "cuba"),
    (re.compile(r"iran|hormuz"), "iran"),
    (re.compile(r"export-control|ai-chip"), "chip"),
    (re.compile(r"bitcoin"), "btc"),
    (re.compile(r"best-ai"), "ai"),
)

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
    event_slug: str = ""


def quiet_side(question: str) -> str | None:
    """Advisory screener only; live trades use the verified watchlist."""
    text = question.lower()
    if _COUNT_RE.search(text):
        return None
    if _NEG_BY_RE.search(text):
        return None
    if _YES_RE.search(text):
        return "YES"
    if _NONE_RE.search(text):
        return None
    if _NO_RE.search(text):
        return "NO"
    return None


def theme(slug: str, event_slug: str = "") -> str:
    """Group correlated contracts by Gamma event and keyword rules."""
    text = f"{event_slug} {slug}".lower()
    for pattern, name in _THEME_RES:
        if pattern.search(text):
            return name
    return event_slug or slug


def is_verified(row: Row) -> bool:
    """True only when (slug, side) is an explicit verified pair."""
    return VERIFIED_SIDES.get(row.slug) == row.side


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


def _after_date(value):
    if value is None:
        return None
    return value.date() if isinstance(value, datetime) else value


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
    tight = low < Decimal("0.80")
    max_spread = SPREAD_TIGHT if tight else SPREAD_MAX
    priority = {slug: index for index, slug in enumerate(VERIFIED_SIDES)}
    best = None
    best_key = None
    for row in rows:
        if not is_verified(row):
            continue
        row_theme = theme(row.slug, row.event_slug) if row.event_slug \
            else row.theme
        if row.theme in used or row_theme in used:
            continue
        cost = all_in_cost(row.ask)
        if not (low <= cost < high):
            continue
        if row.ask - row.bid > max_spread:
            continue
        near = near_usd(row.asks, row.ask)
        if near < NEAR_MIN:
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
            after_date = _after_date(after)
            if after_date is not None and row.end.date() <= after_date:
                continue
        else:
            if end.date() != _ROLL_DATE:
                continue
            if end < now + _ROLL_NEAR or end > ROLL_END_MAX:
                continue
        spread = row.ask - row.bid
        rank = priority.get(row.slug, len(priority))
        if slot == "S1":
            key = (cost, row.symbol)
        else:
            target = TOURNAMENT_TARGET if slot != "ROLL" else ROLL_TARGET
            key = (abs(cost - target), -near, spread, rank, row.symbol)
        if best_key is None or key < best_key:
            best_key = key
            best = row
    return best
