"""Offline tests for bot.bind and venue refusal handling."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bot import bind
from bot.venue import Refused, Venue

SLOT = "S1"
ACCOUNT = "user_test"
AGENT = "agt_test"
HANDLE = "agent-handle"
KEY = "unit-test-secret"
NONCE = "mf1:zatsr65xsn22bgcjkjjcaqe3ukoiri4ethl46fg3"
ANSWER = {
    "order": {
        "id": "ord-123",
        "client_order_id": NONCE,
        "symbol": "BTC-USD",
        "status": "accepted",
        "qty": "0.0001",
        "limit_price": "1",
        "nested": {"b": 2, "a": 1},
    },
    "receipt": {
        "version": 1,
        "key_id": "k1",
        "order_id": "ord-123",
        "client_order_id": NONCE,
        "seq": 4,
        "signature": "c2ln",
    },
}


class FakeVenue:
    instances = []
    answer = ANSWER
    error = None

    def __init__(self, handle, key):
        self.handle = handle
        self.key = key
        self.bodies = []
        FakeVenue.instances.append(self)

    def submit(self, body):
        self.bodies.append(body)
        if FakeVenue.error is not None:
            raise FakeVenue.error
        return FakeVenue.answer


class BindTests(unittest.TestCase):
    def setUp(self):
        FakeVenue.instances = []
        FakeVenue.answer = json.loads(json.dumps(ANSWER))
        FakeVenue.error = None
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.keys_file = self.dir / "keys.env"
        self.keys_file.write_text(
            "# test keys\n"
            "\n"
            f"MAKEFUN_ACCOUNT_ID={ACCOUNT}\n"
            f'S1_HANDLE="{HANDLE}"\n'
            f"S1_AGENT_ID={AGENT}\n"
            f"S1_KEY='{KEY}'\n",
            encoding="utf-8",
        )
        os.chmod(self.keys_file, 0o600)
        self.out = self.dir / "PREDICTED.json"

    def test_nonce_fixture_and_format(self):
        slug = "predicted-predictions-week-01"
        tag = bind.nonce(slug, "user_test", "agt_test")
        self.assertEqual(tag, NONCE)
        body = tag[4:]
        self.assertEqual(len(body), 40)
        self.assertEqual(body, body.lower())
        self.assertNotIn("=", body)
        self.assertNotEqual(bind.nonce(slug, "user_test", "other"), tag)
        self.assertNotEqual(bind.nonce(slug, "other", "agt_test"), tag)

    def test_load_keys_requires_mode_600(self):
        for mode in (0o644, 0o640, 0o700, 0o604):
            os.chmod(self.keys_file, mode)
            with self.assertRaises(PermissionError) as caught:
                bind.load_keys(self.keys_file)
            self.assertNotIn(KEY, str(caught.exception))
        os.chmod(self.keys_file, 0o600)
        keys = bind.load_keys(self.keys_file)
        self.assertEqual(keys["MAKEFUN_ACCOUNT_ID"], ACCOUNT)
        self.assertEqual(keys["S1_HANDLE"], HANDLE)
        self.assertEqual(keys["S1_AGENT_ID"], AGENT)
        self.assertEqual(keys["S1_KEY"], KEY)

    def test_main_refuses_bad_mode_before_venue(self):
        os.chmod(self.keys_file, 0o644)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(PermissionError):
                        bind.main(SLOT, self.out)
        self.assertEqual(FakeVenue.instances, [])
        self.assertFalse(self.out.exists())
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(KEY, err.getvalue())

    def test_main_writes_compact_line_and_prints_only_handle_nonce(self):
        out = io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with redirect_stdout(out):
                    bind.main(SLOT, self.out)
        self.assertEqual(len(FakeVenue.instances), 1)
        venue = FakeVenue.instances[0]
        self.assertEqual((venue.handle, venue.key), (HANDLE, KEY))
        expected_body = {
            "symbol": "BTC-USD",
            "asset_class": "crypto",
            "side": "buy",
            "type": "limit",
            "qty": "0.0001",
            "limit_price": "1",
            "time_in_force": "gtc",
            "client_order_id": NONCE,
        }
        self.assertEqual(venue.bodies, [expected_body])
        raw = self.out.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(raw.count("\n"), 1)
        self.assertNotIn("\r", raw)
        expected_record = {
            "handle": HANDLE,
            "order": FakeVenue.answer["order"],
            "receipt": FakeVenue.answer["receipt"],
        }
        self.assertEqual(
            raw, json.dumps(expected_record, separators=(",", ":")) + "\n"
        )
        self.assertEqual(json.loads(raw), expected_record)
        self.assertNotIn(KEY, raw)
        self.assertEqual(out.getvalue().splitlines(), [HANDLE, NONCE])
        self.assertNotIn(KEY, out.getvalue())

    def test_main_refused_4xx_writes_nothing(self):
        FakeVenue.error = Refused(
            422,
            "order_refused",
            "volume_cap",
            {"reason": "volume_cap", "max_qty": "12.5"},
        )
        out = io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with redirect_stdout(out):
                    with self.assertRaises(Refused) as caught:
                        bind.main(SLOT, self.out)
        exc = caught.exception
        self.assertEqual((exc.status, exc.code, exc.reason),
                         (422, "order_refused", "volume_cap"))
        self.assertEqual(exc.details["max_qty"], "12.5")
        self.assertFalse(self.out.exists())
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(FakeVenue.instances[0].bodies[0]["type"], "limit")

    def test_cli_prints_refusal_code_and_reason_without_key(self):
        FakeVenue.error = Refused(
            409, "idempotency_conflict", "client id conflict", {}
        )
        out, err = io.StringIO(), io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with redirect_stdout(out), redirect_stderr(err):
                    code = bind._cli(["prog", SLOT, str(self.out)])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("idempotency_conflict", err.getvalue())
        self.assertIn("client id conflict", err.getvalue())
        self.assertNotIn(KEY, err.getvalue())
        self.assertFalse(self.out.exists())

    def test_write_failure_leaves_no_partial_file_and_no_output(self):
        out = io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with patch.object(
                    bind.os, "replace", side_effect=OSError("disk full")
                ):
                    with redirect_stdout(out):
                        with self.assertRaises(OSError):
                            bind.main(SLOT, self.out)
        self.assertFalse(self.out.exists())
        temp = self.out.with_name(self.out.name + ".tmp")
        self.assertFalse(temp.exists())
        self.assertEqual(out.getvalue(), "")
        body = FakeVenue.instances[0].bodies[0]
        self.assertEqual(body["client_order_id"], NONCE)

    def test_missing_slot_keys_fail_before_venue_and_never_print_key(self):
        out = io.StringIO()
        with patch.object(bind, "KEYS_PATH", self.keys_file):
            with patch.object(bind, "Venue", FakeVenue):
                with redirect_stdout(out):
                    with self.assertRaises(KeyError):
                        bind.main("S5", self.out)
        self.assertEqual(FakeVenue.instances, [])
        self.assertFalse(self.out.exists())
        self.assertEqual(out.getvalue(), "")

    def test_venue_raises_refused_with_extracted_fields(self):
        error = {
            "code": "order_refused",
            "message": "The order was refused.",
            "details": {"reason": "volume_cap", "max_qty": "12.5"},
        }
        with patch("bot.venue.net.call", return_value=(422, error)) as call:
            with self.assertRaises(Refused) as caught:
                Venue(HANDLE, KEY).submit({"symbol": "X"})
        exc = caught.exception
        self.assertEqual(exc.status, 422)
        self.assertEqual(exc.code, "order_refused")
        self.assertEqual(exc.reason, "volume_cap")
        self.assertEqual(
            exc.details, {"reason": "volume_cap", "max_qty": "12.5"}
        )
        self.assertEqual(call.call_args.kwargs["key"], KEY)

    def test_venue_refused_on_409_and_without_details(self):
        payload = {"code": "idempotency_conflict", "message": "conflict"}
        with patch("bot.venue.net.call", return_value=(409, payload)):
            with self.assertRaises(Refused) as caught:
                Venue(HANDLE, KEY).order("ord-1")
        exc = caught.exception
        self.assertEqual((exc.status, exc.code), (409, "idempotency_conflict"))
        self.assertEqual(exc.reason, "conflict")
        self.assertEqual(exc.details, {})

    def test_venue_429_is_not_refused(self):
        with patch("bot.venue.net.call", return_value=(429, {"code": "rate"})):
            with self.assertRaises(Exception) as caught:
                Venue(HANDLE, KEY).account()
        self.assertNotIsInstance(caught.exception, Refused)

    def test_venue_max_n_pages_orders_with_before(self):
        first = {
            "items": [
                {"client_order_id": "mf1.abcdef12.3"},
                {"client_order_id": "mf1.abcdef12.17"},
                {"client_order_id": "mf1.other.99"},
            ],
            "has_more": True,
            "next_cursor": 500,
        }
        second = {
            "items": [{"client_order_id": "mf1.abcdef12.9"}],
            "has_more": False,
        }
        with patch(
            "bot.venue.net.call", side_effect=[(200, first), (200, second)]
        ) as call:
            self.assertEqual(Venue(HANDLE, KEY).max_n("abcdef12"), 17)
        self.assertEqual(call.call_count, 2)
        urls = [item.args[1] for item in call.call_args_list]
        self.assertEqual(parse_qs(urlsplit(urls[0]).query), {"limit": ["500"]})
        self.assertEqual(
            parse_qs(urlsplit(urls[1]).query),
            {"limit": ["500"], "before": ["500"]},
        )

    def test_venue_window_uses_utc_iso_and_encodes_handle(self):
        with patch("bot.venue.net.call", return_value=(200, {})) as call:
            Venue("my handle", KEY).window()
        method, url = call.call_args.args
        parts = urlsplit(url)
        self.assertEqual(method, "GET")
        self.assertEqual(parts.path, "/v1/agents/my%20handle/window")
        self.assertEqual(
            parse_qs(parts.query),
            {
                "from": ["2026-12-26T23:47:00Z"],
                "to": ["2027-01-02T23:47:00Z"],
                "class": ["prediction"],
            },
        )
        self.assertIsNone(call.call_args.kwargs["key"])

    def test_parse_env_skips_comments_and_splits_first_equal(self):
        text = (
            "# comment\n\n  A = 'one=two'  \n"
            "B=\"quoted\"\nC=plain\n#D=nope\nINVALID\n"
        )
        self.assertEqual(
            bind.parse_env(text),
            {"A": "one=two", "B": "quoted", "C": "plain"},
        )

    def test_venue_window_accepts_custom_range(self):
        start = datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
        with patch("bot.venue.net.call", return_value=(200, {})) as call:
            Venue(HANDLE, KEY).window(start, end)
        query = parse_qs(urlsplit(call.call_args.args[1]).query)
        self.assertEqual(
            query,
            {
                "from": ["2026-12-27T00:00:00Z"],
                "to": ["2026-12-28T00:00:00Z"],
                "class": ["prediction"],
            },
        )


if __name__ == "__main__":
    unittest.main()
