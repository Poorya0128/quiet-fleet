"""Honest Monte Carlo simulation of the four-slot race fleet (P5).

This is a race-odds approximation, not a pure score formula check. It uses
the real all_in_cost and score functions, verified watchlist directions,
an immediate Day-2 bid-ask-plus-fee markdown, and daily mark-to-market
noise on surviving paths. It also reports the live shadow-fleet MPPM range
and the visible Cuba NO leader for comparison.
"""

import math
import random
import sys
from decimal import Decimal

from bot.const import RESERVE, RF_DAY, RF_FIRST, VERIFIED_SIDES
from bot.rules import all_in_cost
from bot.score import score

SEEDS = (1, 2, 3, 4, 5)
TRIALS = 20000
HOURS = 144.0
STEPS = 6
RFS = [RF_FIRST] + [RF_DAY] * 7
RESERVE_F = float(RESERVE)
DEPLOYED_F = 1.0 - RESERVE_F
SHADOW_LOW = 18.0
SHADOW_HIGH = 25.0
CUBA_LEADER = 6.3

CONTRACTS = (
    {
        "slot": "S1",
        "slug": "us-x-iran-effective-ceasefire-continues-through-"
        "december-31-20261130",
        "side": "YES",
        "ask": Decimal("0.88"),
        "bid": Decimal("0.87"),
        "sigma": 0.35,
    },
    {
        "slot": "S2",
        "slug": "us-strike-on-cuba-by-december-31",
        "side": "NO",
        "ask": Decimal("0.885"),
        "bid": Decimal("0.884"),
        "sigma": 0.35,
    },
    {
        "slot": "S3",
        "slug": "will-ai-chip-export-licensing-become-law-this-year",
        "side": "NO",
        "ask": Decimal("0.912"),
        "bid": Decimal("0.893"),
        "sigma": 0.35,
    },
    {
        "slot": "S4",
        "slug": "will-4-jensen-huang-affairs-be-reported-by-december-31",
        "side": "YES",
        "ask": Decimal("0.73"),
        "bid": Decimal("0.71"),
        "sigma": 0.35,
    },
)


def prepared(contract):
    ask = contract["ask"]
    bid = contract["bid"]
    cost = all_in_cost(ask)
    mid = (ask + bid) / Decimal("2")
    item = dict(contract)
    item["cost"] = float(cost)
    item["bid_f"] = float(bid)
    item["p"] = float(mid)
    item["day2"] = (RESERVE_F +
                    DEPLOYED_F * float(bid) / float(cost))
    return item


def day_two_markdown():
    """Return slot -> (day-2 equity, bid / all_in_cost ratio)."""
    result = {}
    for contract in CONTRACTS:
        cost = all_in_cost(contract["ask"])
        ratio = contract["bid"] / cost
        equity = RESERVE_F + DEPLOYED_F * float(ratio)
        result[contract["slot"]] = (equity, float(ratio))
    return result


def max_drawdown(values):
    peak = 1.0
    worst = 0.0
    for value in values:
        if value > peak:
            peak = value
        if peak > 0:
            drop = (peak - value) / peak
            if drop > worst:
                worst = drop
    return worst


def choose_best(scores, drawdowns):
    """Highest score; exact ties go to the lower max_drawdown."""
    if not scores:
        raise ValueError("scores must not be empty")
    return min(scores, key=lambda slot: (-scores[slot], drawdowns[slot]))


def simulate_slot(rng, contract):
    p = contract["p"]
    cost = contract["cost"]
    u = rng.random()
    if u < 1.0 - p:
        t_event = HOURS * math.log(1.0 - u) / math.log(p)
    else:
        t_event = None
    survived = t_event is None
    values = [1.0, contract["day2"]]
    logs = []
    prev_price = contract["bid_f"]
    ln_p = math.log(p)
    for step in range(1, STEPS + 1):
        t = HOURS * step / STEPS
        if t_event is not None and t_event <= t:
            price = 0.0
        elif step == STEPS:
            price = 1.0
        else:
            q = math.exp((1.0 - t / HOURS) * ln_p)
            logit = math.log(q / (1.0 - q))
            frac = math.sqrt((HOURS - t) / HOURS)
            shock = logit + contract["sigma"] * frac * rng.gauss(0.0, 1.0)
            price = 1.0 / (1.0 + math.exp(-shock))
            if price < 0.001:
                price = 0.001
            elif price > 0.999:
                price = 0.999
        equity = RESERVE_F + DEPLOYED_F * price / cost
        values.append(equity)
        if survived and price > 0 and prev_price > 0:
            logs.append(math.log(price / prev_price))
        prev_price = price
    returns = []
    prev = 1.0
    for value in values:
        returns.append(value / prev - 1.0)
        prev = value
    return score(returns, RFS), max_drawdown(values), logs


def simulate_seed(seed, contracts):
    rng = random.Random(seed)
    fleet_scores = []
    fleet_drawdowns = []
    fleet_choices = []
    positive = {slot: 0 for slot in ("S1", "S2", "S3", "S4")}
    drawdowns = {slot: [] for slot in positive}
    vol_sum = {slot: 0.0 for slot in positive}
    vol_sq = {slot: 0.0 for slot in positive}
    vol_n = {slot: 0 for slot in positive}
    for _ in range(TRIALS):
        scores = {}
        dds = {}
        for contract in contracts:
            slot = contract["slot"]
            sc, dd, logs = simulate_slot(rng, contract)
            scores[slot] = sc
            dds[slot] = dd
            drawdowns[slot].append(dd)
            if sc > 0:
                positive[slot] += 1
            for change in logs:
                vol_sum[slot] += change
                vol_sq[slot] += change * change
                vol_n[slot] += 1
        best = choose_best(scores, dds)
        fleet_scores.append(scores[best])
        fleet_drawdowns.append(dds[best])
        fleet_choices.append(best)
    fleet_scores.sort()
    vol = {}
    for slot in positive:
        n = vol_n[slot]
        if n == 0:
            vol[slot] = 0.0
            continue
        mean = vol_sum[slot] / n
        var = max(0.0, vol_sq[slot] / n - mean * mean)
        vol[slot] = math.sqrt(var)
    median = fleet_scores[len(fleet_scores) // 2]
    p05 = fleet_scores[int(len(fleet_scores) * 0.05)]
    p95 = fleet_scores[int(len(fleet_scores) * 0.95)]
    return {
        "seed": seed,
        "fleet_positive": sum(1 for s in fleet_scores if s > 0) / TRIALS,
        "fleet_median": median,
        "fleet_p05": p05,
        "fleet_p95": p95,
        "fleet_gt6": sum(1 for s in fleet_scores if s > 6.0) / TRIALS,
        "slot_positive": {slot: positive[slot] / TRIALS
                          for slot in positive},
        "slot_vol": vol,
        "median_dd": sorted(fleet_drawdowns)[TRIALS // 2],
        "choices": {slot: fleet_choices.count(slot) for slot in positive},
    }


def run_gates(results, markdown):
    gates = []
    for contract in CONTRACTS:
        slot = contract["slot"]
        expected_side = VERIFIED_SIDES.get(contract["slug"])
        ok = expected_side == contract["side"]
        gates.append((f"verified_side {slot}", ok,
                      f"{contract['slug']} {contract['side']}"))
    s4 = next(c for c in CONTRACTS if c["slot"] == "S4")
    gates.append((
        "huang_direction",
        s4["side"] == "YES" and "huang" in s4["slug"],
        f"slot S4 side {s4['side']}",
    ))
    day2_ok = True
    for contract in CONTRACTS:
        cost = all_in_cost(contract["ask"])
        ratio = contract["bid"] / cost
        want = RESERVE_F + DEPLOYED_F * float(ratio)
        got, raw = markdown[contract["slot"]]
        if abs(got - want) > 1e-12 or abs(raw - float(ratio)) > 1e-12:
            day2_ok = False
        if not raw < 1.0:
            day2_ok = False
    gates.append(("day2_markdown", day2_ok,
                  "bid/all_in_cost applied on day 2"))
    tie_scores = {"A": 2.5, "B": 2.5}
    tie_dd = {"A": 0.4, "B": 0.2}
    tie_ok = choose_best(tie_scores, tie_dd) == "B"
    gates.append(("tie_break_drawdown", tie_ok, "equal MPPM picks lower DD"))
    for result in results:
        seed = result["seed"]
        for slot in ("S1", "S2", "S3", "S4"):
            gates.append((
                f"daily_volatility seed {seed} {slot}",
                result["slot_vol"][slot] > 0.002,
                f"std(log price change)={result['slot_vol'][slot]:.4f}",
            ))
        gates.append((
            f"fleet_positive seed {seed}",
            result["fleet_positive"] >= 0.99,
            f"{result['fleet_positive']:.4f}",
        ))
        gates.append((
            f"s1_positive seed {seed}",
            0.84 <= result["slot_positive"]["S1"] <= 0.91,
            f"{result['slot_positive']['S1']:.4f}",
        ))
        gates.append((
            f"s4_positive seed {seed}",
            0.64 <= result["slot_positive"]["S4"] <= 0.75,
            f"{result['slot_positive']['S4']:.4f}",
        ))
        gates.append((
            f"fleet_median_positive seed {seed}",
            result["fleet_median"] > 0.0,
            f"{result['fleet_median']:.2f}",
        ))
        gates.append((
            f"shadow_not_overstated seed {seed}",
            result["fleet_median"] < SHADOW_LOW,
            f"sim {result['fleet_median']:.2f} < shadow {SHADOW_LOW}",
        ))
    return gates


def main():
    contracts = [prepared(contract) for contract in CONTRACTS]
    markdown = day_two_markdown()
    for slot in ("S1", "S2", "S3", "S4"):
        equity, ratio = markdown[slot]
        print(
            f"day2 {slot}: bid/cost={ratio:.4f} "
            f"marked_equity={equity:.4f} "
            f"markdown={(equity - 1.0) * 100:.2f}%"
        )
    results = []
    for seed in SEEDS:
        result = simulate_seed(seed, contracts)
        results.append(result)
        pos = result["slot_positive"]
        vol = result["slot_vol"]
        print(
            f"seed={seed} trials={TRIALS} "
            f"fleet>0={result['fleet_positive']:.4f} "
            f"fleet_med={result['fleet_median']:.2f} "
            f"fleet>6={result['fleet_gt6']:.3f} "
            f"p05={result['fleet_p05']:.2f} "
            f"p95={result['fleet_p95']:.2f} "
            f"S1>0={pos['S1']:.4f} S4>0={pos['S4']:.4f} "
            f"volS1={vol['S1']:.4f} volS4={vol['S4']:.4f} "
            f"medDD={result['median_dd']:.3f} "
            f"choices={result['choices']}"
        )
    medians = sorted(result["fleet_median"] for result in results)
    mid = medians[len(medians) // 2]
    print(
        f"benchmark shadow fleets: MPPM {SHADOW_LOW:.0f}-{SHADOW_HIGH:.0f}+ "
        f"vs simulated fleet median {mid:.2f} "
        f"(ratio {mid / SHADOW_LOW:.2f}x at floor)"
    )
    print(
        f"benchmark visible Cuba NO leader: MPPM ~{CUBA_LEADER:.1f} "
        f"vs simulated fleet median {mid:.2f}"
    )
    gates = run_gates(results, markdown)
    failed = 0
    for name, passed, detail in gates:
        label = "PASS" if passed else "FAIL"
        print(f"{label} {name}: {detail}")
        if not passed:
            failed += 1
    print(f"SUMMARY {len(gates) - failed}/{len(gates)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
