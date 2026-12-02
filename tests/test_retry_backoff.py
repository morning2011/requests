"""Tests for deterministic HTTP retry backoff and Retry-After parsing.

These tests pin the delivery criterion:

    When Retry-After (delta-seconds *or* HTTP-date) is combined with a
    status-code whitelist and idempotent methods, the backoff delays and
    the maximum number of attempts are predictable.

Timing is injected (fixed clock + recording sleeper) for unit/policy tests
and through ``RequestsRetry(_clock=..., _sleeper=...)`` for the real
loopback-server integration tests, so no test actually sleeps.
"""

from __future__ import annotations

import email.utils
import random
import threading
from contextlib import contextmanager

import pytest
from urllib3.util.retry import Retry as URLLib3Retry

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import InvalidHeader, RetryError
from requests.retry import (
    IDEMPOTENT_METHODS,
    RETRY_AFTER_STATUS_CODES,
    RequestsRetry,
    RetryPolicy,
    backoff_delay,
    build_retry,
    coerce_retry,
    get_retry_after,
    is_idempotent_method,
    parse_retry_after,
    should_retry,
)
from tests.testserver.server import (
    RetryAfterHandler,
    Server,
    build_retry_response,
)

# A fixed epoch so HTTP-date arithmetic is exact and reproducible.
FIXED_NOW = 1_800_000_000.0


# ---------------------------------------------------------------------------
# Retry-After parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0", 0.0),
        ("1", 1.0),
        ("120", 120.0),
        ("  7  ", 7.0),
        ("0009", 9.0),
        (3, 3.0),
        (2.5, 2.5),
        (b"11", 11.0),
    ],
)
def test_parse_retry_after_delta_seconds(value, expected):
    assert parse_retry_after(value, now=FIXED_NOW) == expected


def test_parse_retry_after_http_date_future_is_exact():
    value = email.utils.formatdate(FIXED_NOW + 10, usegmt=True)
    assert parse_retry_after(value, now=FIXED_NOW) == pytest.approx(10.0)


def test_parse_retry_after_http_date_past_clamps_to_zero():
    value = email.utils.formatdate(FIXED_NOW - 30, usegmt=True)
    assert parse_retry_after(value, now=FIXED_NOW) == 0.0


@pytest.mark.parametrize(
    "bad",
    ["soon", "", "-1", "1.5", "Mon, 01 Jan 2026", "not a date", None, object()],
)
def test_parse_retry_after_invalid_raises_invalid_header(bad):
    with pytest.raises(InvalidHeader):
        parse_retry_after(bad, now=FIXED_NOW)


def test_get_retry_after_accepts_case_insensitive_mappings():
    assert (
        get_retry_after(
            requests.structures.CaseInsensitiveDict({"Retry-After": "4"}), now=FIXED_NOW
        )
        == 4.0
    )
    assert get_retry_after({"retry-after": "6"}, now=FIXED_NOW) == 6.0
    assert get_retry_after({}, now=FIXED_NOW) is None
    assert get_retry_after(None) is None


# ---------------------------------------------------------------------------
# Deterministic backoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attempt,expected",
    [
        (0, 0.0),
        (1, 0.0),  # first failure: urllib3-compatible zero wait
        (2, 0.2),  # 0.1 * 2**1
        (3, 0.4),  # 0.1 * 2**2
        (4, 0.8),  # 0.1 * 2**3
        (10, 51.2),
    ],
)
def test_backoff_delay_formula(attempt, expected):
    assert backoff_delay(attempt, factor=0.1, max_delay=120.0) == pytest.approx(
        expected
    )


def test_backoff_delay_is_capped():
    assert backoff_delay(20, factor=10.0, max_delay=5.0) == 5.0


def test_backoff_delay_without_cap():
    assert backoff_delay(20, factor=1.0, max_delay=None) == 2**19


def test_backoff_jitter_can_be_deterministic():
    first = backoff_delay(3, 1.0, jitter=0.5, rng=random.Random(42))
    second = backoff_delay(3, 1.0, jitter=0.5, rng=random.Random(42))
    assert first == second
    assert 4.0 <= first < 4.5


# ---------------------------------------------------------------------------
# Decision matrix: whitelist x idempotent methods x Retry-After
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,status,has_retry_after,expected",
    [
        ("GET", 503, False, True),  # whitelisted + idempotent
        ("get", 500, False, True),  # case-insensitive method
        ("PUT", 502, False, True),
        ("HEAD", 503, False, True),
        ("DELETE", 504, False, True),
        ("OPTIONS", 500, False, True),
        ("TRACE", 503, False, True),
        ("POST", 503, False, False),  # not idempotent by default
        ("PATCH", 503, True, False),  # PATCH is not in the default set
        ("POST", 429, True, False),
        ("GET", 404, False, False),  # not whitelisted and no Retry-After
        ("GET", 404, True, False),  # 404 is not a Retry-After status
        ("GET", 429, True, True),  # Retry-After-only status
        ("GET", 503, True, True),
        ("DELETE", 413, True, True),
    ],
)
def test_should_retry_matrix(method, status, has_retry_after, expected):
    assert (
        should_retry(
            method,
            status,
            has_retry_after=has_retry_after,
            total=3,
        )
        is expected
    )


def test_idempotent_set_matches_rfc_and_urllib3_default():
    assert IDEMPOTENT_METHODS == {
        "DELETE",
        "GET",
        "HEAD",
        "OPTIONS",
        "PUT",
        "TRACE",
    }
    assert RETRY_AFTER_STATUS_CODES == frozenset({413, 429, 503})
    for method in IDEMPOTENT_METHODS:
        assert is_idempotent_method(method)
    assert not is_idempotent_method("POST")
    assert is_idempotent_method("POST", allowed_methods={"POST"})
    assert is_idempotent_method("POST", allowed_methods=None)


# ---------------------------------------------------------------------------
# RetryPolicy / engine wiring
# ---------------------------------------------------------------------------


def test_policy_delay_prefers_seconds_retry_after():
    policy = RetryPolicy(total=2, backoff_factor=1.0, clock=lambda: FIXED_NOW)
    assert policy.delay_for(3, {"Retry-After": "7"}, now=FIXED_NOW) == 7.0


def test_policy_delay_parses_http_date_against_clock():
    date_value = email.utils.formatdate(FIXED_NOW + 3, usegmt=True)
    policy = RetryPolicy(clock=lambda: FIXED_NOW)
    assert policy.delay_for(2, {"Retry-After": date_value}) == pytest.approx(3.0)


def test_policy_delay_falls_back_to_exponential_backoff():
    policy = RetryPolicy(backoff_factor=0.1)
    assert policy.delay_for(3, {}) == pytest.approx(0.4)
    assert policy.delay_for(3, None) == pytest.approx(0.4)


def test_policy_retry_after_can_be_capped():
    policy = RetryPolicy(retry_after_max=10.0)
    assert policy.delay_for(1, {"Retry-After": "99"}) == 10.0


def test_policy_to_retry_carries_hooks_and_config():
    sleeps: list[float] = []

    def recorder(seconds):
        sleeps.append(seconds)

    policy = RetryPolicy(
        total=4,
        status_forcelist=[503],
        clock=lambda: 1.0,
        sleeper=recorder,
    )
    retry = policy.to_retry()
    assert isinstance(retry, RequestsRetry)
    assert retry.total == 4
    assert retry.status_forcelist == frozenset({503})
    assert retry._clock() == 1.0
    assert retry._sleeper is recorder

    # The increment -> new-retry transition preserves timing injection.
    new_retry = retry.new(total=3)
    assert type(new_retry) is RequestsRetry
    assert new_retry._clock is retry._clock
    assert new_retry._sleeper is retry._sleeper


def test_build_retry_factory():
    retry = build_retry(total=1, status_forcelist=[500], backoff_factor=0.2)
    assert isinstance(retry, RequestsRetry)
    assert retry.total == 1
    assert retry.status_forcelist == frozenset({500})
    assert retry.backoff_factor == 0.2


def test_coerce_retry_preserves_custom_subclasses_and_upgrades_plain():
    assert type(coerce_retry(3)) is RequestsRetry

    plain = URLLib3Retry(total=2, status_forcelist=[500])
    upgraded = coerce_retry(plain)
    assert isinstance(upgraded, RequestsRetry)
    assert upgraded.total == 2
    # The original collection is preserved verbatim by the upgrade.
    assert set(upgraded.status_forcelist) == {500}

    mine = RequestsRetry(total=1)
    assert coerce_retry(mine) is mine

    class CustomRetry(URLLib3Retry):
        pass

    custom = CustomRetry(total=1)
    assert coerce_retry(custom) is custom


def test_adapter_uses_requests_retry_with_compatible_contract():
    default_adapter = HTTPAdapter()
    assert isinstance(default_adapter.max_retries, RequestsRetry)
    assert default_adapter.max_retries.total == 0
    assert default_adapter.max_retries.read is False

    int_adapter = HTTPAdapter(max_retries=3)
    assert isinstance(int_adapter.max_retries, RequestsRetry)
    assert int_adapter.max_retries.total == 3

    plain_retry = URLLib3Retry(total=1, status_forcelist=[503])
    retry_adapter = HTTPAdapter(max_retries=plain_retry)
    assert isinstance(retry_adapter.max_retries, RequestsRetry)
    assert retry_adapter.max_retries.total == 1


def test_public_entry_points_are_exported():
    assert requests.parse_retry_after is parse_retry_after
    assert requests.utils.parse_retry_after is parse_retry_after
    assert requests.utils.backoff_delay is backoff_delay
    assert requests.RetryPolicy is RetryPolicy
    assert requests.RequestsRetry is RequestsRetry
    assert requests.IDEMPOTENT_METHODS == IDEMPOTENT_METHODS
    assert requests.RETRY_AFTER_STATUS_CODES == RETRY_AFTER_STATUS_CODES
    assert requests.build_retry(total=1).total == 1


# ---------------------------------------------------------------------------
# Raw response rendering / server handler unit checks
# ---------------------------------------------------------------------------


def test_build_retry_response_renders_all_forms():
    seconds_response = build_retry_response(503, 5, retry_after_kind="seconds")
    assert b"HTTP/1.1 503 Service Unavailable\r\n" in seconds_response
    assert b"Retry-After: 5\r\n" in seconds_response
    assert b"Content-Length: 0\r\n" in seconds_response

    date_value = email.utils.formatdate(FIXED_NOW + 2, usegmt=True)
    date_response = build_retry_response(429, FIXED_NOW + 2, retry_after_kind="date")
    assert f"Retry-After: {date_value}\r\n".encode("ascii") in date_response

    raw_response = build_retry_response(
        503, "Wed, 02 Dec 2026 19:30:00 GMT", retry_after_kind="raw"
    )
    assert b"Retry-After: Wed, 02 Dec 2026 19:30:00 GMT\r\n" in raw_response


# ---------------------------------------------------------------------------
# Loopback integration: the delivery criterion, end to end
# ---------------------------------------------------------------------------


@contextmanager
def local_retry_server(handler):
    """Start ``handler`` on a raw :class:`Server` and shut it down cleanly.

    The stop event is set *before* waiting for the server thread so a
    handler blocked in its keep-alive read loop exits promptly; ``join``
    is bounded so a misbehaving handler cannot hang the test run.
    """
    close_event = threading.Event()
    handler.stop_event = close_event
    server = Server(handler, wait_to_close_event=close_event)
    server.start()
    if not server.ready_event.wait(Server.WAIT_EVENT_TIMEOUT):
        raise RuntimeError("Retry test server failed to become ready")
    try:
        yield f"http://{server.host}:{server.port}"
    finally:
        close_event.set()
        server.stop_event.wait(Server.WAIT_EVENT_TIMEOUT)
        server._close_server_sock_ignore_errors()
        server.join(timeout=Server.WAIT_EVENT_TIMEOUT)


def session_with(retry):
    session = requests.Session()
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def test_criterion_seconds_form_whitelist_idempotent_get():
    """Seconds Retry-After + whitelist + GET: exact waits and attempt count."""
    sleeps: list[float] = []
    handler = RetryAfterHandler(failures=2, status=503, retry_after=2)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(
            total=2,
            status_forcelist=[503],
            _sleeper=sleeps.append,
        )
        response = session_with(retry).get(url + "/criterion-seconds")

    assert response.status_code == 200
    assert handler.request_count == 3  # initial + 2 retries
    assert [record.method for record in handler.requests] == ["GET", "GET", "GET"]
    assert sleeps == [2.0, 2.0]  # predictable backoff for every retry


def test_criterion_http_date_form_whitelist_idempotent_get():
    """HTTP-date Retry-After + whitelist + GET: date math is exact with a clock."""
    sleeps: list[float] = []
    date_value = email.utils.formatdate(FIXED_NOW + 4, usegmt=True)
    handler = RetryAfterHandler(
        failures=2,
        status=429,
        retry_after=date_value,
        retry_after_kind="raw",
    )
    with local_retry_server(handler) as url:
        retry = RequestsRetry(
            total=2,
            status_forcelist=[429],
            _clock=lambda: FIXED_NOW,
            _sleeper=sleeps.append,
        )
        response = session_with(retry).get(url + "/criterion-date")

    assert response.status_code == 200
    assert handler.request_count == 3
    assert sleeps == [4.0, 4.0]  # HTTP-date parsed against the fixed clock


def test_exponential_backoff_schedule_without_retry_after():
    """With no Retry-After, the deterministic factor schedule is observed."""
    sleeps: list[float] = []
    handler = RetryAfterHandler(failures=3, status=500, retry_after=None)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(
            total=3,
            status_forcelist=[500],
            backoff_factor=0.1,
            _sleeper=sleeps.append,
        )
        response = session_with(retry).get(url + "/backoff")

    assert response.status_code == 200
    assert handler.request_count == 4
    # First failure waits 0 (skipped); subsequent waits are 0.2 and 0.4.
    assert sleeps == [pytest.approx(0.2), pytest.approx(0.4)]


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "OPTIONS", "TRACE"])
def test_idempotent_methods_are_retried_exactly_once(method):
    handler = RetryAfterHandler(failures=1, status=503, retry_after=0)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(total=1, status_forcelist=[503], _sleeper=lambda _s: None)
        response = session_with(retry).request(method, url + "/idempotent")

    assert response.status_code == 200
    assert handler.request_count == 2
    assert all(record.method == method for record in handler.requests)


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_non_idempotent_methods_are_not_retried(method):
    handler = RetryAfterHandler(failures=5, status=503, retry_after=0)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(total=3, status_forcelist=[503], _sleeper=lambda _s: None)
        response = session_with(retry).request(method, url + "/non-idempotent")

    assert response.status_code == 503
    assert handler.request_count == 1


@pytest.mark.parametrize(
    "total,expected_requests",
    [(0, 1), (1, 2), (3, 4)],
)
def test_max_retry_count_is_predictable_when_budget_exhausted(total, expected_requests):
    handler = RetryAfterHandler(failures=10, status=503, retry_after=0)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(
            total=total, status_forcelist=[503], _sleeper=lambda _s: None
        )
        session = session_with(retry)
        with pytest.raises(RetryError):
            session.get(url + "/exhausted")

    assert handler.request_count == expected_requests


def test_status_outside_whitelist_is_not_retried():
    handler = RetryAfterHandler(failures=5, status=404, retry_after=1)
    with local_retry_server(handler) as url:
        # 404 is neither in the explicit whitelist nor a Retry-After status.
        retry = RequestsRetry(
            total=3, status_forcelist=[500, 502, 503], _sleeper=lambda _s: None
        )
        response = session_with(retry).get(url + "/not-whitelisted")

    assert response.status_code == 404
    assert handler.request_count == 1


def test_malformed_retry_after_reaches_invalid_header_boundary():
    """A bad header through the classic urllib3 Retry entry maps to InvalidHeader."""
    handler = RetryAfterHandler(
        failures=1,
        status=503,
        retry_after="not-a-valid-retry-after",
        retry_after_kind="raw",
    )
    with local_retry_server(handler) as url:
        # Classic public entry: a plain urllib3 Retry passed to HTTPAdapter.
        retry = URLLib3Retry(total=2, status_forcelist=[500, 503])
        session = session_with(retry)
        with pytest.raises(InvalidHeader):
            session.get(url + "/malformed-retry-after")

    assert handler.request_count == 1


def test_wait_cancellation_exception_stops_chain_cleanly():
    """If the wait boundary raises (e.g. cancellation), no further attempt happens."""

    class CancellationError(Exception):
        pass

    def cancelling_sleeper(_seconds):
        raise CancellationError("retry wait cancelled")

    handler = RetryAfterHandler(failures=5, status=503, retry_after=1)
    with local_retry_server(handler) as url:
        retry = RequestsRetry(
            total=3,
            status_forcelist=[503],
            _sleeper=cancelling_sleeper,
        )
        with pytest.raises(CancellationError):
            session_with(retry).get(url + "/cancelled")

    # The first failure was observed and the wait failed before any retry.
    assert handler.request_count == 1


def test_retry_policy_entry_drives_full_adapter_chain():
    """The new RetryPolicy -> to_retry -> HTTPAdapter entry point is consistent."""
    sleeps: list[float] = []
    handler = RetryAfterHandler(failures=1, status=503, retry_after=3)
    policy = RetryPolicy(total=2, status_forcelist=[503], sleeper=sleeps.append)
    with local_retry_server(handler) as url:
        session = requests.Session()
        session.mount("http://", HTTPAdapter(max_retries=policy.to_retry()))
        response = session.get(url + "/policy-entry")

    assert response.status_code == 200
    assert handler.request_count == 2
    assert sleeps == [3.0]
