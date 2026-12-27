"""Offline tests for bot.market discovery and book parsing."""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bot import market, net, rules

UTC = timezone.utc
DAY = datetime(2027, 1, 1, 4, 59, tzinfo=UTC)


def _gamma(**overrides):
    base = {
        "closed": False, "acceptingOrders": True,
        "outcomes": '["Yes", "No"]',
        "clobTokenIds": '["tok-yes", "tok-no"]',
        "endDate": "2027-01-01T04:59:00Z", "version": "v1",
    }
    base.update(overrides)
    return base


def _asset(slug, symbols, listed=True):
    return {"slug": slug, "symbols": symbols, "listed": listed}


class MarketParsingTests(unittest.TestCase):
    def test_outcomes_string_or_list_and_filters(self):
        self.assertEqual(market.parse_outcomes('["Yes", "No"]'), ["Yes", "No"])
        self.assertEqual(market.parse_outcomes(["Yes", "No"]), ["Yes", "No"])
        self.assertIsNone(market.parse_outcomes("not json"))
        self.assertIsNone(market.parse_outcomes(None))
        self.assertIsNotNone(market._gamma_candidate(_gamma()))
        listed = _gamma(outcomes=["Yes", "No"])
        self.assertIsNotNone(market._gamma_candidate(listed))
        reversed_gamma = _gamma(outcomes='["No", "Yes"]')
        mapping, _ = market._gamma_candidate(reversed_gamma)
        self.assertEqual(mapping, {"no": "tok-yes", "yes": "tok-no"})
        for outcomes in ('["Yes"]', '"Yes"', None):
            self.assertIsNone(market._gamma_candidate(_gamma(outcomes=outcomes)))
        for bad in (
            _gamma(closed=True), _gamma(closed=None),
            _gamma(acceptingOrders=False), _gamma(acceptingOrders=None),
            _gamma(endDate=""), _gamma(clobTokenIds="bad"),
        ):
            self.assertIsNone(market._gamma_candidate(bad))
        missing = _gamma()
        del missing["closed"]
        self.assertIsNone(market._gamma_candidate(missing))

    def test_outcome_map_and_event_slug(self):
        over = _gamma(
            outcomes='["Over", "Under"]',
            clobTokenIds='["tok-over", "tok-under"]',
            events=[{"slug": "match-total"}],
        )
        self.assertEqual(
            market.outcome_map(over), {"over": "tok-over",
                                       "under": "tok-under"}
        )
        self.assertEqual(market.event_slug(over), "match-total")
        self.assertEqual(market.event_slug(_gamma(events=[])), "")
        self.assertEqual(market.event_slug(_gamma(events=[{"slug": " "}])), "")
        self.assertIsNone(market.outcome_map(_gamma(outcomes='["Yes"]')))
        self.assertIsNone(market.outcome_map(_gamma(outcomes='["", "No"]')))

    def test_token_ids_v1_and_v2(self):
        gamma = _gamma(positionIds='["v2y", "v2n"]')
        self.assertEqual(market.token_ids(gamma), ("tok-yes", "tok-no"))
        gamma = _gamma(
            version="v2", positionIds='["pos-y", "pos-n"]',
            clobTokenIds='["clob-y", "clob-n"]',
        )
        self.assertEqual(market.token_ids(gamma), ("pos-y", "pos-n"))
        listed = _gamma(version="v2", positionIds=["a", "b"])
        self.assertEqual(market.token_ids(listed), ("a", "b"))
        self.assertIsNone(market.token_ids(_gamma(version="v2")))
        self.assertEqual(
            market.token_ids(_gamma(clobTokenIds=["a", "b"])), ("a", "b")
        )
        for bad in ("not json", '["only"]', '["a", ""]', "[1, 2]", None):
            self.assertIsNone(market.token_ids(_gamma(clobTokenIds=bad)))

    def test_gamma_slug_is_last_nonempty_path_part(self):
        base = "https://polymarket.com/market/"
        self.assertEqual(market.gamma_slug(base + "abc-def/"), "abc-def")
        self.assertEqual(market.gamma_slug(base + "abc?x=1#frag"), "abc")
        self.assertEqual(market.gamma_slug(base + "a%20b"), "a b")
        for bad in ("https://polymarket.com/", "", None):
            self.assertIsNone(market.gamma_slug(bad))

    def test_parse_time_accepts_both_formats_as_utc(self):
        second = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
        self.assertEqual(market.parse_time("2027-01-01T04:59:00Z"), DAY)
        self.assertEqual(market.parse_time("2026-12-27 14:00:00+00"), second)
        shifted = market.parse_time("2026-12-27T09:00:00-05:00")
        self.assertEqual(shifted, second)
        self.assertEqual(shifted.tzinfo, UTC)
        for bad in ("", "not a time", None, 123):
            self.assertIsNone(market.parse_time(bad))

    def test_end_times_plain_and_game(self):
        end, start = market.end_times(_gamma())
        self.assertEqual((end, start), (DAY, None))
        self.assertEqual(end.tzinfo, UTC)
        gamma = _gamma(endDate=None, gameStartTime="2026-12-27 14:00:00+00")
        end, start = market.end_times(gamma)
        self.assertEqual(start, datetime(2026, 12, 27, 14, 0, tzinfo=UTC))
        self.assertEqual(end, start + timedelta(hours=4))
        both = _gamma(
            endDate="2027-01-03T15:15:00Z",
            gameStartTime="2027-01-03 15:15:00+00",
        )
        end, start = market.end_times(both)
        self.assertEqual(end, datetime(2027, 1, 3, 15, 15, tzinfo=UTC))
        self.assertEqual(start, end)
        self.assertIsNone(market.end_times(_gamma(endDate=None)))
        self.assertIsNone(market.end_times(_gamma(endDate=None, gameStartTime="bad")))

    def test_parse_books_sorts_and_tolerates_missing_sides(self):
        payload = [
            {
                "asset_id": "t1",
                "bids": [
                    {"price": "0.40", "size": "10"},
                    {"price": "0.90", "size": "2.5"},
                ],
                "asks": [
                    {"price": "0.97", "size": "4"},
                    {"price": "0.93", "size": "1.25"},
                ],
            },
            {"asset_id": "t2", "bids": [],
             "asks": [{"price": "0.5", "size": "2"}]},
            {"asset_id": "t3"},
            {"bids": []},
        ]
        parsed = market.parse_books(payload)
        self.assertEqual(list(parsed), ["t1", "t2", "t3"])
        self.assertEqual(
            parsed["t1"],
            (
                [(Decimal("0.90"), Decimal("2.5")),
                 (Decimal("0.40"), Decimal("10"))],
                [(Decimal("0.93"), Decimal("1.25")),
                 (Decimal("0.97"), Decimal("4"))],
            ),
        )
        self.assertEqual(parsed["t2"], ([], [(Decimal("0.5"), Decimal("2"))]))
        self.assertEqual(parsed["t3"], ([], []))
        self.assertEqual(market.parse_books({"not": "a list"}), {})


class BooksTests(unittest.TestCase):
    def test_books_batches_by_50_and_posts_token_ids(self):
        tokens = [f"t{i}" for i in range(120)]
        calls = []

        def fake_call(method, url, body=None, key=None):
            calls.append((method, url, body, key))
            payload = [
                {
                    "asset_id": item["token_id"],
                    "bids": [{"price": "0.40", "size": "1"},
                             {"price": "0.50", "size": "2"}],
                    "asks": [{"price": "0.70", "size": "3"},
                             {"price": "0.60", "size": "4"}],
                }
                for item in body
            ]
            return 200, payload

        with patch("bot.market.net.call", side_effect=fake_call):
            result = market.books(tokens)
        self.assertEqual([len(call[2]) for call in calls], [50, 50, 20])
        self.assertTrue(all(call[0] == "POST" for call in calls))
        self.assertTrue(all(call[1] == market.CLOB_BOOKS for call in calls))
        self.assertTrue(all(call[3] is None for call in calls))
        self.assertEqual(calls[0][2][0], {"token_id": "t0"})
        self.assertEqual(calls[0][2][-1], {"token_id": "t49"})
        self.assertEqual(calls[2][2][-1], {"token_id": "t119"})
        self.assertEqual(set(result), set(tokens))
        bids, asks = result["t77"]
        self.assertEqual(bids[0], (Decimal("0.50"), Decimal("2")))
        self.assertEqual(asks[0], (Decimal("0.60"), Decimal("4")))

    def test_books_empty_tokens_and_non_2xx(self):
        with patch("bot.market.net.call") as mocked:
            self.assertEqual(market.books([]), {})
        mocked.assert_not_called()
        with patch("bot.market.net.call", return_value=(400, {"code": "x"})):
            with self.assertRaises(net.Down):
                market.books(["t1"])

    def test_market_records_chunks_symbols_by_50(self):
        symbols = [f"S{i}" for i in range(51)]
        urls = []

        def fake_call(method, url):
            urls.append(url)
            return 200, {"items": []}

        with patch("bot.market.net.call", side_effect=fake_call):
            self.assertEqual(market._market_records(symbols), [])
        self.assertEqual(len(urls), 2)
        first = parse_qs(urlsplit(urls[0]).query)["symbols"][0].split(",")
        second = parse_qs(urlsplit(urls[1]).query)["symbols"][0].split(",")
        self.assertEqual((len(first), second), (50, ["S50"]))


class ScanTests(unittest.TestCase):
    def test_full_scan(self):
        first = [
            _asset("slug-one", ["S1_YES.POLYMARKET", "S1_NO.POLYMARKET"]),
            _asset("hidden", ["HID_YES.POLYMARKET", "HID_NO.POLYMARKET"], False),
            _asset("game", ["GAME_YES.POLYMARKET", "GAME_NO.POLYMARKET"]),
            _asset("empty-g", ["EMPTY_YES.POLYMARKET", "EMPTY_NO.POLYMARKET"]),
            _asset("bad-g", ["BAD_YES.POLYMARKET", "BAD_NO.POLYMARKET"]),
        ]
        second = [_asset("no-url", ["NOURL_YES.POLYMARKET", "NOURL_NO.POLYMARKET"])]
        pages = {
            "": {"items": first, "has_more": True, "next_cursor": "c2"},
            "c2": {"items": second, "has_more": False},
        }

        def rec(sym, question, slug):
            link = "https://polymarket.com/market/" + slug if slug else None
            return {"symbol": sym, "question": question, "url": link}

        records = [
            rec("S1_YES.POLYMARKET", "Q1?", "slug-one"),
            rec("S1_NO.POLYMARKET", "Q1?", "slug-one"),
            rec("GAME_YES.POLYMARKET", "Team A vs Team B", "game-slug/"),
            rec("GAME_NO.POLYMARKET", "Team A vs Team B", "game-slug/"),
            rec("EMPTY_YES.POLYMARKET", "Empty?", "empty-slug"),
            rec("EMPTY_NO.POLYMARKET", "Empty?", "empty-slug"),
            rec("BAD_YES.POLYMARKET", "Bad?", "bad-slug"),
            rec("BAD_NO.POLYMARKET", "Bad?", "bad-slug"),
            rec("NOURL_YES.POLYMARKET", "No url?", None),
        ]
        gammas = {
            "slug-one": [_gamma()],
            "game-slug": [_gamma(
                version="v2", positionIds='["tok-gy", "tok-gn"]',
                outcomes=["Yes", "No"], endDate=None,
                gameStartTime="2026-12-27 14:00:00+00",
            )],
            "empty-slug": [],
            "bad-slug": [_gamma(closed=True)],
        }
        urls = []

        def fake_call(method, url, body=None, key=None):
            urls.append(url)
            if "/v1/assets" in url:
                cursor = parse_qs(urlsplit(url).query).get("cursor", [""])[0]
                return 200, pages[cursor]
            if "/v1/markets" in url:
                return 200, {"items": records}
            return 200, gammas[parse_qs(urlsplit(url).query)["slug"][0]]

        def book(bid, ask):
            return ([(Decimal(bid), Decimal("10"))],
                    [(Decimal(ask), Decimal("20"))])

        books_map = {
            "tok-yes": book("0.88", "0.90"),
            "tok-no": book("0.10", "0.11"),
            "tok-gy": book("0.55", "0.60"),
            "tok-gn": book("0.60", "0.60"),
        }
        now = datetime(2026, 12, 27, 12, tzinfo=UTC)
        with patch("bot.market.net.call", side_effect=fake_call):
            with patch("bot.market.books", return_value=books_map) as mocked:
                rows = market.scan(now)
        mocked.assert_called_once_with(["tok-yes", "tok-no", "tok-gy", "tok-gn"])
        self.assertEqual(len(rows), 3)
        found = {row.symbol: row for row in rows}
        self.assertEqual(set(found), {
            "S1_YES.POLYMARKET", "S1_NO.POLYMARKET", "GAME_YES.POLYMARKET",
        })
        yes = found["S1_YES.POLYMARKET"]
        self.assertIsInstance(yes, rules.Row)
        self.assertEqual(
            (yes.slug, yes.side, yes.question, yes.token),
            ("slug-one", "YES", "Q1?", "tok-yes"),
        )
        self.assertEqual((yes.bid, yes.ask), (Decimal("0.88"), Decimal("0.90")))
        self.assertEqual(yes.asks, [(Decimal("0.90"), Decimal("20"))])
        self.assertEqual(yes.end, DAY)
        self.assertIsNone(yes.game_start)
        self.assertEqual(yes.theme, rules.theme("slug-one"))
        no = found["S1_NO.POLYMARKET"]
        self.assertEqual((no.side, no.token), ("NO", "tok-no"))
        self.assertEqual((no.bid, no.ask), (Decimal("0.10"), Decimal("0.11")))
        game = found["GAME_YES.POLYMARKET"]
        self.assertEqual((game.side, game.question), ("YES", "Team A vs Team B"))
        self.assertEqual(game.theme, rules.theme("game-slug"))
        self.assertEqual(
            game.game_start, datetime(2026, 12, 27, 14, tzinfo=UTC)
        )
        self.assertEqual(game.end, datetime(2026, 12, 27, 18, tzinfo=UTC))
        asset_urls = [url for url in urls if "/v1/assets" in url]
        self.assertEqual(len(asset_urls), 2)
        self.assertIn("cursor=c2", asset_urls[1])
        market_urls = [url for url in urls if "/v1/markets" in url]
        self.assertEqual(len(market_urls), 1)
        self.assertNotIn("HID_", market_urls[0])
        gamma_slugs = sorted(
            parse_qs(urlsplit(url).query)["slug"][0]
            for url in urls if "gamma-api" in url
        )
        self.assertEqual(
            gamma_slugs, ["bad-slug", "empty-slug", "game-slug", "slug-one"]
        )

    def test_scan_maps_non_yes_no_outcomes_and_event_slug(self):
        assets = {
            "items": [{
                "slug": "total-goals",
                "symbols": ["OV1.POLYMARKET", "UN1.POLYMARKET"],
                "listed": True,
            }],
            "has_more": False,
        }
        records = {
            "items": [
                {"symbol": "OV1.POLYMARKET", "question": "Over 2.5?",
                 "outcome": "Over",
                 "url": "https://polymarket.com/market/total-goals/?x=1"},
                {"symbol": "UN1.POLYMARKET", "question": "Over 2.5?",
                 "outcome": "Under",
                 "url": "https://polymarket.com/market/total-goals/?x=1"},
            ]
        }
        gamma = [{
            "closed": False,
            "acceptingOrders": True,
            "outcomes": '["Over", "Under"]',
            "clobTokenIds": '["tok-over", "tok-under"]',
            "endDate": "2027-01-01T04:59:00Z",
            "events": [{"slug": "match-total-event"}],
        }]

        def fake_call(method, url, body=None, key=None):
            if "/v1/assets" in url:
                return 200, assets
            if "/v1/markets" in url:
                return 200, records
            return 200, gamma

        books_map = {
            "tok-over": ([(Decimal("0.50"), Decimal("10"))],
                         [(Decimal("0.55"), Decimal("20"))]),
            "tok-under": ([(Decimal("0.40"), Decimal("10"))],
                          [(Decimal("0.45"), Decimal("20"))]),
        }
        now = datetime(2026, 12, 27, 12, tzinfo=UTC)
        with patch("bot.market.net.call", side_effect=fake_call):
            with patch("bot.market.books", return_value=books_map):
                rows = market.scan(now)
        found = {row.side: row for row in rows}
        self.assertEqual(set(found), {"OVER", "UNDER"})
        self.assertEqual(found["OVER"].token, "tok-over")
        self.assertEqual(found["UNDER"].token, "tok-under")
        self.assertEqual(found["OVER"].event_slug, "match-total-event")
        self.assertEqual(found["OVER"].theme, "match-total-event")
        self.assertEqual(found["UNDER"].slug, "total-goals")
