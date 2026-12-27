"""Constants for the quiet fleet bot."""

from datetime import datetime, timezone
from decimal import Decimal

WIN_FROM = datetime(2026, 12, 26, 23, 47, tzinfo=timezone.utc)
WIN_TO = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
BASE_ENTRY_END = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
BASE_END_MAX = datetime(2027, 1, 2, 11, 47, tzinfo=timezone.utc)
S5_END_MAX = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
ROLL_FROM = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)
ROLL_BUY_END = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
ROLL_END_MAX = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
ALL_STOP = datetime(2027, 1, 2, 21, 0, tzinfo=timezone.utc)
FEE = Decimal("0.05")
COST_PAD = Decimal("0.002")
LIMIT_PAD = Decimal("0.010")
RESERVE = Decimal("0.015")
CLIP_MAX = 2000
CLIP_MIN = 250
LEFT_MIN = 300
SPREAD_MAX = Decimal("0.03")
SPREAD_TIGHT = Decimal("0.015")
DEPTH_MIN = 5000
NEAR_MIN = Decimal("1500")
RF_FIRST = 0.0000010586
RF_DAY = 0.000057528
TICK_S = 15
HOLD_POLL_S = 300
SCAN_S = 300
FILL_WAIT_S = 2
PAUSE_MAX_S = 3600
HTTP_TIMEOUT_S = 20
BACKOFF = (1, 2, 4, 8, 16, 32, 60)
RETRY_DEFAULT_S = 5
REJECT_WAIT_S = 60
REJECT_MAX = 5
ROLL_MIN_EQUITY = 50000
SELL_MIN_BID = Decimal("0.985")
SELL_FLOOR = Decimal("0.98")
SELL_PAD = Decimal("0.003")
SELL_MAX_QTY = 5000
CHASE_MAX = Decimal("0.03")
NEWS_DROP = Decimal("0.08")
S5_MAX_COUNT = 2
TOURNAMENT_TARGET = Decimal("0.55")
ROLL_TARGET = Decimal("0.70")
HARVEST_GAIN = Decimal("0.20")
BREAKER_LOSS = Decimal("0.10")
BREAKER_SKIP_SLOTS = ()
STAGE_SPREAD = Decimal("0.015")
STAGE_SCALE = Decimal("0.5")
BANDS = {
    "S1": (Decimal("0.80"), Decimal("0.95")),
    "S2": (Decimal("0.30"), Decimal("0.76")),
    "S3": (Decimal("0.30"), Decimal("0.76")),
    "S4": (Decimal("0.30"), Decimal("0.76")),
    "S5": (Decimal("0.30"), Decimal("0.76")),
    "ROLL": (Decimal("0.55"), Decimal("0.85")),
}
VERIFIED_SIDES = {
    "us-x-iran-effective-ceasefire-continues-through-december-31-20261130":
        "YES",
    "us-strike-on-cuba-by-december-31": "NO",
    "will-ai-chip-export-licensing-become-law-this-year": "NO",
    "will-export-control-chip-security-become-law-this-year": "NO",
    "will-4-jensen-huang-affairs-be-reported-by-december-31": "YES",
    "israel-x-iran-ceasefire-continues-through-december-28": "YES",
    "israel-x-iran-ceasefire-continues-through-december-31-415": "YES",
    "cuban-regime-falls-in-2026": "NO",
    "cuban-regime-falls-by-june-30-2027": "NO",
    "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682":
        "NO",
    "jensen-huang-announced-resignation-or-removal-again-by-december-31-2026":
        "NO",
    "will-the-us-invade-cuba-in-2026": "NO",
    "will-the-us-invade-iran-before-2027": "NO",
    "will-the-iranian-regime-fall-by-the-end-of-2026": "NO",
    "strait-of-hormuz-traffic-returns-to-normal-by-december-31": "NO",
    "will-satoshi-move-any-bitcoin-by-june-30-2027": "NO",
    "russia-x-ukraine-ceasefire-by-december-31-2026": "NO",
    "will-avengers-doomsday-be-the-top-grossing-movie-of-2026": "NO",
    "pete-hegseth-out-as-secretary-of-defense-by-december-31": "NO",
    "putin-out-before-2027-346": "NO",
    "trump-out-as-president-before-2027": "NO",
    "will-andrew-yang-win-the-2028-democratic-presidential-nomination": "NO",
}
