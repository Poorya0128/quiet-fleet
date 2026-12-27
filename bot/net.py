"""HTTP client with retries for predicted.gg and the Polymarket public API."""

import http.client
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .const import BACKOFF, HTTP_TIMEOUT_S, RETRY_DEFAULT_S

USER_AGENT = "quiet-fleet/1.0"
AUTH_SCHEME = "Bearer"


def auth_value(key):
    """Build the Authorization header value without embedding a literal key."""
    return f"{AUTH_SCHEME} {key}"


class Down(Exception):
    """Raised when a request fails after every try."""


def _parse_json(raw: bytes, strict: bool):
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        if strict:
            raise
        return {}


def _retry_seconds(value):
    if value is None:
        return RETRY_DEFAULT_S
    text = str(value).strip()
    if not text:
        return RETRY_DEFAULT_S
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return RETRY_DEFAULT_S
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def _backoff(attempt):
    return BACKOFF[min(attempt, len(BACKOFF) - 1)]


def call(method, url, body=None, key=None, sleep=time.sleep, tries=7):
    """Send a JSON request and return (status, parsed body), retrying on faults."""
    headers = {"User-Agent": USER_AGENT}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = auth_value(key)
    last = "no attempt"
    for attempt in range(tries):
        request = urllib.request.Request(
            url, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(
                request, timeout=HTTP_TIMEOUT_S
            ) as response:
                status = response.status
                raw = response.read()
            if 200 <= status < 300:
                try:
                    return status, _parse_json(raw, strict=True)
                except ValueError as exc:
                    last = f"invalid JSON: {exc}"
                    sleep(_backoff(attempt))
                    continue
            return status, _parse_json(raw, strict=False)
        except urllib.error.HTTPError as exc:
            status = exc.code
            header_map = exc.headers
            retry_after = (
                header_map.get("Retry-After") if header_map else None
            )
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            finally:
                exc.close()
            payload = _parse_json(raw, strict=False)
            if status in (429, 503):
                last = f"HTTP {status}"
                sleep(_retry_seconds(retry_after))
                continue
            if 500 <= status < 600:
                last = f"HTTP {status}"
                sleep(_backoff(attempt))
                continue
            return status, payload
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            last = f"{type(exc).__name__}: {exc}"
            sleep(_backoff(attempt))
    raise Down(f"{method} {url} failed after {tries} tries: {last}")
