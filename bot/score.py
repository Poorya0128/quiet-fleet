"""Pure scoring for the predicted race."""

import math

from .const import RF_DAY, RF_FIRST


def score(returns: list, rfs: list) -> float:
    day_returns = [float(value) for value in list(returns)[:8]]
    raw_rfs = list(rfs)[:8]
    if raw_rfs:
        day_rfs = [float(value) for value in raw_rfs]
    else:
        day_rfs = [RF_FIRST]
    while len(day_returns) < 8:
        day_returns.append(0.0)
    while len(day_rfs) < 8:
        day_rfs.append(RF_DAY)
    total = 0.0
    for ret, rf in zip(day_returns, day_rfs):
        growth = 1.0 + ret
        if growth <= 0.0:
            return -100.0
        ratio = growth / (1.0 + rf)
        if ratio < 0.6:
            return -100.0
        total += ratio ** -9
    raw = -(365.0 / 9.0) * math.log(total / 8.0)
    if raw < -100.0:
        return -100.0
    return raw
