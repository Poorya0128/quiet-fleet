"""Tests for scoring in bot.score."""

from decimal import Decimal
from unittest import TestCase, main

from bot.const import RF_DAY, RF_FIRST
from bot.score import score

RFS = [RF_FIRST] + [RF_DAY] * 7


class ScoreTests(TestCase):
    def test_guide_fixtures(self):
        self.assertAlmostEqual(score([], []), -0.018, delta=0.001)
        self.assertAlmostEqual(score([0, 0.04423504], []), 1.651,
                               delta=0.001)
        days_two_six = [0, 0.02, 0.02, 0.02, 0.02, 0.02]
        self.assertAlmostEqual(score(days_two_six, []), 4.346, delta=0.001)
        self.assertAlmostEqual(score([0, -0.05], []), -2.889, delta=0.001)
        self.assertAlmostEqual(score([0, 0.60], []), 5.313, delta=0.001)

    def test_all_zero_returns_with_explicit_rfs(self):
        got = score([0] * 8, RFS)
        self.assertIsInstance(got, float)
        self.assertAlmostEqual(got, -0.018, delta=0.001)

    def test_padding_matches_explicit_days(self):
        padded = score([0, 0.02], [])
        explicit = score([0, 0.02] + [0] * 6, RFS)
        self.assertAlmostEqual(padded, explicit, places=12)
        no_returns = score([], [RF_FIRST])
        self.assertAlmostEqual(no_returns, -0.018, delta=0.001)

    def test_any_nonpositive_growth_scores_minus_100(self):
        for returns in [
            [0, -1.0],
            [0, -1.5],
            [-1.0],
            [0, 0.02, -2.0],
            [2.0, -1.0],
        ]:
            self.assertEqual(score(returns, []), -100.0)

    def test_floor_at_minus_100(self):
        self.assertEqual(score([0, -0.99], []), -100.0)
        self.assertEqual(score([0, -0.5], RFS), -100.0)

    def test_inputs_not_mutated_and_extra_days_ignored(self):
        returns = [0, 0.02]
        rfs = [RF_FIRST, RF_DAY]
        returns_copy = list(returns)
        rfs_copy = list(rfs)
        base = score(returns, rfs)
        self.assertEqual(returns, returns_copy)
        self.assertEqual(rfs, rfs_copy)
        long_returns = [0, 0.02] + [0] * 6 + [-0.99]
        long_rfs = RFS + [RF_DAY]
        self.assertAlmostEqual(
            score(long_returns, long_rfs), base, places=12
        )

    def test_decimal_inputs_are_accepted(self):
        got = score(
            [Decimal("0"), Decimal("0.02")],
            [Decimal("0.0000010586"), Decimal("0.000057528")],
        )
        self.assertAlmostEqual(got, score([0, 0.02], RFS), places=12)


if __name__ == "__main__":
    main()
