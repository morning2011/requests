"""
requests.retry
~~~~~~~~~~~~~~

Deterministic HTTP retry backoff and ``Retry-After`` parsing.

Requests delegates the actual retry loop to urllib3's
:class:`~urllib3.util.retry.Retry`.  This module provides the requests-owned
pieces that make the retry behaviour predictable and testable:

* :func:`parse_retry_after` understands both forms of the ``Retry-After``
  header defined by RFC 9110: delta-seconds (``"120"``) and an HTTP-date
  (``"Wed, 02 Dec 2026 19:30:00 GMT"``).  A clock can be injected so the
  date arithmetic is deterministic.
* :func:`backoff_delay` implements the exponential backoff formula with no
  random jitter by default, so the scheduled wait for every attempt is known
  in advance.
* :func:`should_retry` / :func:`is_idempotent_method` encode the combination
  of a status-code whitelist and the idempotent-method allowlist.
* :class:`RetryPolicy` is a small declarative configuration object and
  :class:`RequestsRetry` is the urllib3 ``Retry`` subclass wired into
  :class:`requests.adapters.HTTPAdapter` so the whole request call chain uses
  the helpers above.  An injectable clock and sleeper let tests assert the
  exact delays without real waiting.

The module is intentionally additive: the historical
``HTTPAdapter(max_retries=...)`` contract (an integer or a urllib3
``Retry``) is unchanged.
"""

from __future__ import annotations

import email.utils
import random
import re
import time
from collections.abc import Callable, Collection, Mapping
from datetime import timezone
from itertools import takewhile
from typing import Any

from urllib3.exceptions import InvalidHeader as URLLib3InvalidHeader
from urllib3.util.retry import Retry as URLLib3Retry

from .exceptions import InvalidHeader as RequestsInvalidHeader

__all__ = (
    "DEFAULT_BACKOFF_FACTOR",
    "DEFAULT_BACKOFF_MAX",
    "DEFAULT_STATUS_FORCELIST",
    "IDEMPOTENT_METHODS",
    "RETRYABLE_METHODS",
    "RETRY_AFTER_STATUS_CODES",
    "Retry",
    "RequestsRetry",
    "RetryConfig",
    "RetryPolicy",
    "backoff_delay",
    "build_retry",
    "coerce_retry",
    "get_retry_after",
    "is_idempotent_method",
    "is_retryable_method",
    "parse_retry_after",
    "should_retry",
)

#: Status codes for which a ``Retry-After`` header alone makes a response
#: retryable when no explicit ``status_forcelist`` matches.  This is the
#: same set urllib3 uses by default (``413``, ``429``, ``503``).
RETRY_AFTER_STATUS_CODES: frozenset[int] = frozenset({413, 429, 503})

#: HTTP methods that are idempotent per RFC 9110 Section 9.2 and are
#: therefore safe to retry automatically.  ``POST`` and ``PATCH`` are not
#: part of the default set because they are not idempotent in general.
IDEMPOTENT_METHODS: frozenset[str] = frozenset(
    {"DELETE", "GET", "HEAD", "OPTIONS", "PUT", "TRACE"}
)

#: Alias kept for callers that think of the allowlist as "retryable methods".
RETRYABLE_METHODS: frozenset[str] = IDEMPOTENT_METHODS

#: A convenient default status whitelist for requests-level retry policies:
#: rate limiting and the common transient server errors.  Callers may pass
#: their own list (including an empty one) to override it.
DEFAULT_STATUS_FORCELIST: frozenset[int] = frozenset({429, 500, 502, 503, 504})

#: Default exponential-backoff factor (``0`` keeps the historical requests
#: behaviour of no exponential waiting unless ``Retry-After`` asks for it).
DEFAULT_BACKOFF_FACTOR: float = 0.0

#: Default upper bound for exponential backoff, matching urllib3.
DEFAULT_BACKOFF_MAX: float = 120.0

#: Delta-seconds production per RFC 9110: optional leading/trailing
#: whitespace around one or more ASCII digits.
_DELTA_SECONDS_RE = re.compile(r"^\s*([0-9]+)\s*$")

Clock = Callable[[], float]
Sleeper = Callable[[float], None]


def _header_text(value: str | bytes | int | float | None) -> str:
    """Normalise a ``Retry-After`` header value to ``str``."""
    if value is None:
        raise RequestsInvalidHeader("Invalid Retry-After header: None")
    if isinstance(value, bytes):
        try:
            return value.decode("ascii")
        except UnicodeDecodeError as exc:
            raise RequestsInvalidHeader(
                f"Invalid Retry-After header: {value!r}"
            ) from exc
    if isinstance(value, bool):
        # ``bool`` is a subclass of ``int``; a header value is never a bool.
        raise RequestsInvalidHeader(f"Invalid Retry-After header: {value!r}")
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        raise RequestsInvalidHeader(f"Invalid Retry-After header: {value!r}")
    return value


def parse_retry_after(
    value: str | bytes | int | float | None,
    now: float | None = None,
) -> float:
    """Parse a ``Retry-After`` header value into non-negative seconds.

    Both representations from RFC 9110 are supported:

    * delta-seconds, e.g. ``"120"`` (whitespace around the digits is
      tolerated);
    * an HTTP-date, e.g. ``"Wed, 02 Dec 2026 19:30:00 GMT"``.  The remaining
      time is computed against ``now`` (epoch seconds), defaulting to
      :func:`time.time`.  Pass a fixed ``now`` to make date parsing
      deterministic.

    A date in the past (or a delta of ``0``) yields ``0.0``, meaning the
    retry may happen immediately.  Values that cannot be parsed raise
    :class:`requests.exceptions.InvalidHeader`.
    """
    text = _header_text(value)

    # Numeric inputs are a convenience for direct callers/tests; header
    # values arriving from a response are always strings and go through the
    # RFC grammar below.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(float(value), 0.0)

    match = _DELTA_SECONDS_RE.match(text)
    if match is not None:
        seconds = float(int(match.group(1)))
    else:
        try:
            retry_date = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError) as exc:
            raise RequestsInvalidHeader(f"Invalid Retry-After header: {text}") from exc

        if retry_date.tzinfo is None:
            # HTTP-date values are always expressed in GMT; be strict about
            # treating a timezone-less date as UTC rather than local time.
            retry_date = retry_date.replace(tzinfo=timezone.utc)

        current = time.time() if now is None else float(now)
        seconds = retry_date.timestamp() - current

    # A negative delay (past HTTP-date) means "retry immediately".
    return max(seconds, 0.0)


def get_retry_after(
    headers: Mapping[str, Any] | Any | None,
    now: float | None = None,
) -> float | None:
    """Return the parsed ``Retry-After`` delay from a headers mapping.

    Accepts any mapping-like object with a ``get`` method (notably
    :class:`requests.structures.CaseInsensitiveDict` and urllib3's
    ``HTTPHeaderDict``).  Returns ``None`` when the header is absent.
    """
    if headers is None:
        return None

    value: Any = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter("Retry-After")
        except Exception:  # pragma: no cover - defensive for odd header maps
            value = None

    if value is None and isinstance(headers, Mapping):
        # Fallback for plain, case-sensitive mappings that use lowercase.
        for key, candidate in headers.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                value = candidate
                break

    if value is None:
        return None
    return parse_retry_after(value, now=now)


def backoff_delay(
    attempt: int,
    factor: float = DEFAULT_BACKOFF_FACTOR,
    max_delay: float | None = DEFAULT_BACKOFF_MAX,
    *,
    jitter: float = 0.0,
    rng: random.Random | None = None,
) -> float:
    """Compute the deterministic backoff delay for a failed attempt.

    ``attempt`` is the 1-based number of consecutive failed attempts
    observed so far (the same convention urllib3 uses for its history
    length).  The delay before the retry that follows failure ``n`` is
    ``factor * 2 ** (n - 1)`` for ``n >= 2``; the first failure waits
    ``0`` seconds.  The result is clamped to ``max_delay`` (pass ``None``
    for no cap).

    Jitter is off by default so the schedule is fully predictable.  When
    ``jitter`` is positive a value in ``[0, jitter)`` is added; supplying
    ``rng`` makes even the jitter deterministic.
    """
    if attempt is None or int(attempt) <= 1 or float(factor) <= 0:
        delay = 0.0
    else:
        delay = float(factor) * (2 ** (int(attempt) - 1))
        if max_delay is not None:
            delay = min(delay, float(max_delay))

    if jitter and float(jitter) > 0:
        generator = rng if rng is not None else random
        delay += generator.random() * float(jitter)

    return float(max(0.0, delay))


def normalize_method(method: str | None) -> str:
    """Return the upper-cased, whitespace-stripped HTTP method."""
    if method is None:
        return ""
    return str(method).strip().upper()


def is_idempotent_method(
    method: str | None,
    allowed_methods: Collection[str] | None = IDEMPOTENT_METHODS,
) -> bool:
    """Return whether ``method`` is in the idempotent-method allowlist.

    A ``None`` allowlist means "all methods are allowed", matching
    urllib3's semantics.
    """
    if allowed_methods is None:
        return True
    normalized = normalize_method(method)
    return normalized in {normalize_method(candidate) for candidate in allowed_methods}


# Backwards/descriptive alias.
is_retryable_method = is_idempotent_method


def should_retry(
    method: str | None,
    status_code: int | None,
    *,
    status_forcelist: Collection[int] | None = DEFAULT_STATUS_FORCELIST,
    allowed_methods: Collection[str] | None = IDEMPOTENT_METHODS,
    total: int | bool | None = 3,
    respect_retry_after_header: bool = True,
    has_retry_after: bool = False,
    retry_after_statuses: Collection[int] = RETRY_AFTER_STATUS_CODES,
) -> bool:
    """Decide whether a response is worth retrying.

    The decision is the combination required by the task criterion:

    1. the method must be idempotent (or explicitly allowed);
    2. the status must be in the explicit whitelist, **or** a
       ``Retry-After`` header is present on one of the standard
       rate-limit/unavailable statuses and a retry budget remains.

    The logic mirrors :meth:`urllib3.util.retry.Retry.is_retry` so a
    policy evaluated here agrees with the engine running the request.
    """
    if not is_idempotent_method(method, allowed_methods):
        return False

    if status_code is None:
        return False

    if status_forcelist and status_code in set(status_forcelist):
        return True

    return bool(
        total
        and respect_retry_after_header
        and has_retry_after
        and status_code in set(retry_after_statuses)
    )


class RetryPolicy:
    """Declarative, deterministic retry configuration.

    Bundles the retry budget, the status-code whitelist, the idempotent
    method allowlist and the backoff/Retry-After timing knobs.  Call
    :meth:`to_retry` to obtain a :class:`RequestsRetry` that can be passed
    as ``HTTPAdapter(max_retries=...)``::

        policy = RetryPolicy(total=3, status_forcelist=[429, 503])
        adapter = HTTPAdapter(max_retries=policy.to_retry())

    Every timing value is deterministic unless ``backoff_jitter`` is set.
    ``clock`` and ``sleeper`` are intended for tests: they replace
    :func:`time.time` (used for HTTP-date arithmetic) and :func:`time.sleep`
    (used between attempts) without monkeypatching the global time module.
    """

    def __init__(
        self,
        total: int | bool | None = 3,
        *,
        max_retries: int | bool | None = None,
        connect: int | None = None,
        read: int | None = None,
        redirect: int | bool | None = None,
        status: int | None = None,
        other: int | None = None,
        status_forcelist: Collection[int] | None = DEFAULT_STATUS_FORCELIST,
        allowed_methods: Collection[str] | None = IDEMPOTENT_METHODS,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        backoff_jitter: float = 0.0,
        respect_retry_after_header: bool = True,
        retry_after_max: float | None = None,
        raise_on_redirect: bool = True,
        raise_on_status: bool = True,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        # ``max_retries`` is an alias for ``total`` for callers that prefer
        # the requests/HTTPAdapter terminology.
        if max_retries is not None:
            total = max_retries

        self.total = total
        self.connect = connect
        self.read = read
        self.redirect = redirect
        self.status = status
        self.other = other
        self.status_forcelist = (
            frozenset(status_forcelist) if status_forcelist is not None else None
        )
        self.allowed_methods = (
            frozenset(normalize_method(m) for m in allowed_methods)
            if allowed_methods is not None
            else None
        )
        self.backoff_factor = float(backoff_factor)
        self.backoff_max = float(backoff_max)
        self.backoff_jitter = float(backoff_jitter)
        self.respect_retry_after_header = respect_retry_after_header
        self.retry_after_max = retry_after_max
        self.raise_on_redirect = raise_on_redirect
        self.raise_on_status = raise_on_status
        self.clock = clock
        self.sleeper = sleeper

    def clock_now(self) -> float:
        """Return the current time, using the injected clock if present."""
        return self.clock() if self.clock is not None else time.time()

    def delay_for(
        self,
        attempt: int,
        headers: Mapping[str, Any] | Any | None = None,
        *,
        now: float | None = None,
    ) -> float:
        """Return the deterministic wait for ``attempt`` failed tries.

        A parseable, positive ``Retry-After`` value takes precedence (as in
        urllib3); otherwise the exponential backoff schedule is used.
        """
        if self.respect_retry_after_header and headers is not None:
            current = (
                now
                if now is not None
                else (self.clock() if self.clock is not None else None)
            )
            retry_after = get_retry_after(headers, now=current)
            if retry_after is not None and retry_after > 0:
                if self.retry_after_max is not None:
                    retry_after = min(retry_after, float(self.retry_after_max))
                return retry_after

        return backoff_delay(
            attempt,
            self.backoff_factor,
            self.backoff_max,
            jitter=self.backoff_jitter,
        )

    def is_retryable(
        self,
        method: str | None,
        status_code: int | None,
        *,
        has_retry_after: bool = False,
    ) -> bool:
        """Thin wrapper around :func:`should_retry` using this policy."""
        return should_retry(
            method,
            status_code,
            status_forcelist=self.status_forcelist,
            allowed_methods=self.allowed_methods,
            total=self.total,
            respect_retry_after_header=self.respect_retry_after_header,
            has_retry_after=has_retry_after,
        )

    def to_retry(self, **overrides: Any) -> RequestsRetry:
        """Build the urllib3-compatible :class:`RequestsRetry` engine."""
        kwargs: dict[str, Any] = {
            "total": self.total,
            "connect": self.connect,
            "read": self.read,
            "redirect": self.redirect,
            "status": self.status,
            "other": self.other,
            "status_forcelist": (
                frozenset(self.status_forcelist)
                if self.status_forcelist is not None
                else None
            ),
            "allowed_methods": (
                frozenset(self.allowed_methods)
                if self.allowed_methods is not None
                else None
            ),
            "backoff_factor": self.backoff_factor,
            "backoff_max": self.backoff_max,
            "backoff_jitter": self.backoff_jitter,
            "respect_retry_after_header": self.respect_retry_after_header,
            "raise_on_redirect": self.raise_on_redirect,
            "raise_on_status": self.raise_on_status,
            "_clock": self.clock,
            "_sleeper": self.sleeper,
        }
        kwargs.update(overrides)
        return RequestsRetry(**kwargs)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            "RetryPolicy("
            f"total={self.total!r}, status_forcelist={sorted(self.status_forcelist or ())!r}, "
            f"allowed_methods={sorted(self.allowed_methods or ())!r}, "
            f"backoff_factor={self.backoff_factor!r})"
        )


#: Descriptive alias for callers that prefer "config" terminology.
RetryConfig = RetryPolicy


class RequestsRetry(URLLib3Retry):
    """urllib3 :class:`~urllib3.util.retry.Retry` using requests' helpers.

    The retry counting and exhaustion semantics are entirely inherited from
    urllib3; only the timing/parsing seams are replaced so that the exact
    same deterministic functions are used by :class:`RetryPolicy` and by
    :class:`requests.adapters.HTTPAdapter`.

    ``_clock`` and ``_sleeper`` are private injection points used by tests
    and :meth:`RetryPolicy.to_retry`; production code leaves them as
    ``None`` and the real :func:`time.time` / :func:`time.sleep` are used.
    """

    #: Single source of truth for the Retry-After-only status set.
    RETRY_AFTER_STATUS_CODES: frozenset[int] = RETRY_AFTER_STATUS_CODES  # type: ignore[assignment]

    def __init__(
        self,
        *args: Any,
        _clock: Clock | None = None,
        _sleeper: Sleeper | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._clock: Clock | None = _clock
        self._sleeper: Sleeper | None = _sleeper

    # -- Retry-After parsing -------------------------------------------------

    def parse_retry_after(self, retry_after: str) -> float:
        """Parse via :func:`parse_retry_after` with the injected clock.

        Requests' own :class:`~requests.exceptions.InvalidHeader` is
        converted to urllib3's ``InvalidHeader`` so the adapter's existing
        exception mapping turns it back into a requests
        :class:`~requests.exceptions.InvalidHeader` with the request
        attached.
        """
        now = self._clock() if self._clock is not None else None
        try:
            return parse_retry_after(retry_after, now=now)
        except RequestsInvalidHeader as exc:
            raise URLLib3InvalidHeader(str(exc)) from exc

    # -- Backoff -------------------------------------------------------------

    def get_backoff_time(self) -> float:
        """Deterministic exponential backoff using :func:`backoff_delay`.

        The consecutive-history convention is identical to urllib3's
        implementation so retry schedules do not shift when requests
        adopts this subclass.
        """
        consecutive_errors_len = len(
            list(
                takewhile(
                    lambda history: history.redirect_location is None,
                    reversed(self.history),
                )
            )
        )
        backoff_value = backoff_delay(
            consecutive_errors_len,
            self.backoff_factor,
            self.backoff_max,
        )
        if self.backoff_jitter != 0.0:
            backoff_value += random.random() * self.backoff_jitter
            backoff_value = min(self.backoff_max, backoff_value)
        return float(max(0.0, backoff_value))

    def _sleep(self, seconds: float) -> None:
        """Sleep through the injected sleeper or the real ``time.sleep``."""
        if self._sleeper is not None:
            self._sleeper(seconds)
        else:
            time.sleep(seconds)

    def sleep_for_retry(self, response: Any) -> bool:
        retry_after = self.get_retry_after(response)
        if retry_after:
            self._sleep(retry_after)
            return True
        return False

    def _sleep_backoff(self) -> None:
        backoff = self.get_backoff_time()
        if backoff <= 0:
            return
        self._sleep(backoff)

    def new(self, **kw: Any) -> RequestsRetry:
        # Mirror urllib3's parameter list and carry the timing hooks across
        # the increment -> new-retry transition.
        params: dict[str, Any] = dict(
            total=self.total,
            connect=self.connect,
            read=self.read,
            redirect=self.redirect,
            status=self.status,
            other=self.other,
            allowed_methods=self.allowed_methods,
            status_forcelist=self.status_forcelist,
            backoff_factor=self.backoff_factor,
            backoff_max=self.backoff_max,
            raise_on_redirect=self.raise_on_redirect,
            raise_on_status=self.raise_on_status,
            history=self.history,
            remove_headers_on_redirect=self.remove_headers_on_redirect,
            respect_retry_after_header=self.respect_retry_after_header,
            backoff_jitter=self.backoff_jitter,
        )
        params.update(kw)
        params["_clock"] = self._clock
        params["_sleeper"] = self._sleeper
        return type(self)(**params)

    @classmethod
    def from_retry(
        cls,
        retry: URLLib3Retry,
        *,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> RequestsRetry:
        """Copy the configuration of a plain urllib3 ``Retry`` into a
        :class:`RequestsRetry`."""
        return cls(
            total=retry.total,
            connect=retry.connect,
            read=retry.read,
            redirect=retry.redirect,
            status=retry.status,
            other=retry.other,
            allowed_methods=retry.allowed_methods,
            status_forcelist=retry.status_forcelist,
            backoff_factor=retry.backoff_factor,
            backoff_max=retry.backoff_max,
            raise_on_redirect=retry.raise_on_redirect,
            raise_on_status=retry.raise_on_status,
            history=retry.history,
            remove_headers_on_redirect=retry.remove_headers_on_redirect,
            respect_retry_after_header=retry.respect_retry_after_header,
            backoff_jitter=retry.backoff_jitter,
            _clock=clock,
            _sleeper=sleeper,
        )


#: Convenience alias so ``from requests.retry import Retry`` yields the
#: requests-owned, urllib3-compatible retry engine.
Retry = RequestsRetry


def coerce_retry(
    retries: URLLib3Retry | int | bool | None,
) -> URLLib3Retry:
    """Normalise an ``HTTPAdapter(max_retries=...)`` value to a ``Retry``.

    * A :class:`RequestsRetry` is returned unchanged (including any injected
      clock/sleeper).
    * An exact ``urllib3.util.retry.Retry`` is copied into a
      :class:`RequestsRetry` so the requests parsing/backoff helpers drive
      the call chain.
    * Third-party ``Retry`` subclasses are returned untouched so their
      overridden behaviour remains in effect.
    * Integers/booleans/``None`` are converted with
      :meth:`urllib3.util.retry.Retry.from_int` semantics.
    """
    if isinstance(retries, RequestsRetry):
        return retries
    if type(retries) is URLLib3Retry:
        return RequestsRetry.from_retry(retries)
    if isinstance(retries, URLLib3Retry):
        return retries
    return RequestsRetry.from_int(retries)  # type: ignore[arg-type]


def build_retry(
    total: int | bool | None = 3,
    **policy_kwargs: Any,
) -> RequestsRetry:
    """Build a deterministic :class:`RequestsRetry` from policy kwargs.

    This is a thin factory around :class:`RetryPolicy`; any keyword accepted
    by ``RetryPolicy`` may be supplied (for example
    ``status_forcelist``, ``allowed_methods`` or ``backoff_factor``).
    """
    return RetryPolicy(total, **policy_kwargs).to_retry()
