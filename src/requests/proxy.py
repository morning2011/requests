"""
requests.proxy
~~~~~~~~~~~~~~

Explicit environment-proxy and ``NO_PROXY`` matching for Requests.

This module is the small, dependency-free core shared by
:mod:`requests.utils` and :mod:`requests.sessions`.  Routing decisions made
by the module-level ``requests.get`` API, by ``Session`` requests, by
prepared requests sent directly with :meth:`Session.send` and by the redirect
chain all go through the same rules, so the priority and the matching
result are unambiguous.

Precedence (highest first)
--------------------------

1. A ``NO_PROXY``/``no_proxy`` entry matching the target URL makes the
   request connect directly.  The bypass decision is evaluated before any
   proxy value is selected.
2. The scheme-specific environment variable wins for its scheme:
   ``http_proxy``/``HTTP_PROXY`` for ``http://`` URLs and
   ``https_proxy``/``HTTPS_PROXY`` for ``https://`` URLs.
3. ``all_proxy``/``ALL_PROXY`` is the fallback for every scheme.
4. Explicit ``proxies`` mappings passed to a request or configured on a
   :class:`~requests.Session` keep the historical request-over-session
   merge behaviour; environment variables only fill keys that were not
   configured.

Case rules
----------

For every variable the lowercase name is preferred.  The uppercase variant
is used when the lowercase name is unset or empty (the same "empty means
unset" rule the legacy ``should_bypass_proxies`` helper used, and the rule
used by curl).  When ``REQUEST_METHOD`` is present in the environment
(CGI execution), the uppercase ``HTTP_PROXY`` value is ignored so the
CVE-2016-1000110 protection is preserved; the lowercase ``http_proxy``
variable is still honoured.

``NO_PROXY`` entry matching
---------------------------

Entries are comma separated; whitespace around entries is ignored.  Each
entry is a host pattern with an optional ``:port``:

``example.com``
    Exact host *or* any label subdomain (``www.example.com``), any port.
    Label boundaries are respected, so ``notexample.com`` does not match.
``.example.com``
    Leading dot is accepted and treated like the bare domain entry.
``example.com:8080``
    Domain boundary match plus an explicit port.
``example.com:80``
    Matches ``http://example.com/`` because the effective port of
    ``http`` is 80 (and ``example.com:443`` matches ``https://``).
``127.0.0.1`` / ``127.0.0.1:8080``
    Exact IPv4 address, optionally with a port.  IPv4 CIDR ranges such as
    ``192.168.0.0/24`` are supported as well; the URL host must itself be
    an IP literal (no DNS resolution is performed).
``::1`` / ``[::1]`` / ``[::1]:8080``
    Bare or bracketed IPv6 literals, optionally with a port.
``fe80::/10``
    IPv6 CIDR range.
``*.example.com``
    Wildcard domain: ``*`` is a glob that may span labels, matching
    ``www.example.com`` and ``a.b.example.com``; a leading ``*.`` pattern
    also matches the apex domain itself.  Other glob fragments such as
    ``*example.com`` and ``example.*`` are supported through ``fnmatch``.
``*``
    Matches every host (optionally restricted with a port, e.g. ``*:8080``).

Host comparison is case-insensitive and a single trailing DNS dot is
normalised.  Malformed entries are ignored rather than raising, so an
unusual ``NO_PROXY`` value can never break the request path; the platform
``proxy_bypass`` matcher remains as an additional compatibility fallback.

Delivery marker (task 55, 辰): environment proxy and NO_PROXY port matching.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

#: Default effective ports used when a URL does not spell out a port.
DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}

#: Canonical proxy keys and the (lowercase, uppercase) environment names.
PROXY_ENV_NAMES: Mapping[str, tuple[str, str]] = {
    "http": ("http_proxy", "HTTP_PROXY"),
    "https": ("https_proxy", "HTTPS_PROXY"),
    "all": ("all_proxy", "ALL_PROXY"),
    "no_proxy": ("no_proxy", "NO_PROXY"),
}


@dataclass(frozen=True)
class NoProxyRule:
    """A single parsed ``NO_PROXY`` entry.

    ``kind`` is one of ``"all"``, ``"cidr"``, ``"ip"``, ``"domain"`` and
    ``"wildcard"``.  ``pattern`` is the normalised (lower-cased, bracket and
    trailing-dot stripped) host pattern.  ``port`` is the explicit port from
    the entry or ``None`` when the entry matches every port.  ``network`` and
    ``address`` hold the parsed :mod:`ipaddress` objects for CIDR/IP rules.
    """

    kind: str
    pattern: str
    port: int | None = None
    network: Any = None
    address: Any = None


@dataclass(frozen=True)
class Target:
    """The normalized ``(scheme, host, port)`` of a request URL."""

    scheme: str
    host: str | None
    port: int | None


def _parse_port(text: str) -> int | None:
    """Return ``text`` as a valid TCP/IP port or ``None`` if it is not one."""
    if text and text.isascii() and text.isdigit():
        port = int(text)
        if 1 <= port <= 65535:
            return port
    return None


def split_host_port(entry: str) -> tuple[str, int | None]:
    """Split a raw ``NO_PROXY`` entry into ``(host_pattern, port)``.

    Supports plain ``host``, ``host:port``, bracketed IPv6 (``[::1]`` and
    ``[::1]:8080``).  Bare IPv6 literals (including forms like ``::1:8080``
    which are themselves valid IPv6 addresses) are returned whole so they
    can be classified as IP literals instead of being misread as a port.
    """
    text = entry.strip()
    if not text:
        return "", None

    if text.startswith("["):
        closing = text.find("]")
        if closing != -1:
            host = text[1:closing]
            remainder = text[closing + 1 :]
            if remainder.startswith(":"):
                return host, _parse_port(remainder[1:])
            return host, None
        # Malformed bracket notation; fall through to the generic parser.

    # A complete IP literal (IPv4 or bare IPv6) has no separate port.
    try:
        ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        return text, None

    # A single colon separates a DNS/IPv4 host from an explicit port.
    if text.count(":") == 1:
        host, _, port_text = text.rpartition(":")
        port = _parse_port(port_text)
        if port is not None or port_text == "":
            return host, port

    return text, None


def parse_no_proxy(value: str | None) -> tuple[NoProxyRule, ...]:
    """Parse a ``NO_PROXY``/``no_proxy`` value into ordered match rules.

    The returned tuple is deterministic; matching is OR-ed across rules so
    entry order does not change the boolean result.  Invalid entries are
    skipped (or kept as literal patterns) instead of raising.
    """
    if value is None:
        return ()
    if not isinstance(value, str):  # defensive: callers may pass other types
        value = str(value)

    rules: list[NoProxyRule] = []
    for raw_entry in value.split(","):
        # The legacy matcher removed every space; collapse all whitespace so
        # "host, host" and tab/space padded entries behave identically.
        entry = "".join(raw_entry.split())
        if not entry:
            continue

        host, port = split_host_port(entry)
        host = host.lower()
        host = host.lstrip(".")  # leading dots are optional boundaries
        host = host.rstrip(".")  # tolerate a trailing FQDN dot
        if not host:
            continue

        if host == "*":
            rules.append(NoProxyRule(kind="all", pattern="*", port=port))
            continue

        if "/" in host:
            try:
                network = ipaddress.ip_network(host, strict=False)
            except (ValueError, TypeError):
                network = None
            if network is not None:
                rules.append(
                    NoProxyRule(kind="cidr", pattern=host, port=port, network=network)
                )
                continue

        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            rules.append(
                NoProxyRule(kind="ip", pattern=host, port=port, address=address)
            )
        elif "*" in host or "?" in host:
            rules.append(NoProxyRule(kind="wildcard", pattern=host, port=port))
        else:
            rules.append(NoProxyRule(kind="domain", pattern=host, port=port))

    return tuple(rules)


def parse_target(url: str) -> Target:
    """Extract the normalized scheme/host/port from a request URL.

    ``urllib.parse.urlparse`` already lower-cases ``hostname`` and strips the
    brackets from IPv6 literals.  Malformed ports/IPv6 are tolerated by
    falling back to a small textual extraction.
    """
    try:
        parsed = urlparse(url)
        try:
            host = parsed.hostname
        except ValueError:
            host = None
        try:
            port = parsed.port
        except ValueError:
            port = None
        scheme = (parsed.scheme or "").lower()
        if host is not None:
            host = host.lower().rstrip(".")
        if host is not None or scheme:
            return Target(scheme=scheme, host=host, port=port)
    except (ValueError, TypeError):
        pass

    match = re.match(
        r"^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^@/]*@)?"
        r"(?:\[(?P<ipv6>[^\]]*)\]|(?P<host>[^/:?#]+))"
        r"(?::(?P<port>\d+))?",
        url,
    )
    if not match:
        return Target(scheme="", host=None, port=None)
    host = match.group("ipv6") or match.group("host")
    port_text = match.group("port")
    return Target(
        scheme="",
        host=host.lower().rstrip(".") if host else None,
        port=int(port_text) if port_text else None,
    )


def _port_matches(rule_port: int | None, target: Target) -> bool:
    if rule_port is None:
        # An entry without a port applies to every port.
        return True
    effective_port = target.port
    if effective_port is None:
        # No explicit port in the URL: use the scheme's default port so
        # ``no_proxy=host:80`` covers ``http://host/``.
        effective_port = DEFAULT_PORTS.get(target.scheme)
    return rule_port == effective_port


def _host_matches(rule: NoProxyRule, target_host: str) -> bool:
    if rule.kind == "all":
        return True

    if rule.kind == "ip":
        try:
            address = ipaddress.ip_address(target_host)
            return address == rule.address
        except (ValueError, TypeError):
            return False

    if rule.kind == "cidr":
        try:
            address = ipaddress.ip_address(target_host)
            # Comparing an IPv4 address against an IPv6 network (or the
            # reverse) raises TypeError; treat it as a non-match.
            return address in rule.network
        except (ValueError, TypeError):
            return False

    if rule.kind == "domain":
        # Exact name or a label-boundary suffix (``example.com`` matches
        # ``www.example.com`` but not ``notexample.com``).
        return target_host == rule.pattern or target_host.endswith("." + rule.pattern)

    if rule.kind == "wildcard":
        if fnmatch.fnmatchcase(target_host, rule.pattern):
            return True
        # A leading ``*.`` pattern is a domain suffix as well: it matches
        # the apex domain and any deeper subdomain with a label boundary.
        if rule.pattern.startswith("*."):
            base = rule.pattern[2:]
            return target_host == base or target_host.endswith("." + base)

    return False


def rule_matches(rule: NoProxyRule, url: str | Target) -> bool:
    """Return whether a single parsed rule matches ``url``."""
    target = url if isinstance(url, Target) else parse_target(url)
    if target.host is None:
        return False
    return _port_matches(rule.port, target) and _host_matches(rule, target.host)


def _environment_value(
    lowercase_name: str,
    uppercase_name: str,
    environ: Mapping[str, str] | None = None,
    *,
    ignore_uppercase: bool = False,
) -> str | None:
    """Read a proxy variable with explicit lowercase-first precedence.

    A missing or empty lowercase value falls back to the uppercase variant
    (empty means unset, matching curl and the legacy requests behaviour).
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    lowercase_value = env.get(lowercase_name)
    if lowercase_value is not None and lowercase_value.strip() != "":
        return lowercase_value
    if ignore_uppercase:
        return None
    uppercase_value = env.get(uppercase_name)
    if uppercase_value is not None and uppercase_value.strip() != "":
        return uppercase_value
    return None


def get_no_proxy_environment(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the effective ``NO_PROXY`` value (lowercase name preferred)."""
    return _environment_value("no_proxy", "NO_PROXY", environ)


def read_proxy_environment(
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read the four proxy environment variables with explicit precedence.

    Returns a mapping with any of the keys ``"http"``, ``"https"``,
    ``"all"`` and ``"no_proxy"`` that have a non-empty effective value.
    Case precedence is lowercase-first for every variable; the CGI
    ``HTTP_PROXY`` injection guard is applied to the uppercase name.
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    result: dict[str, str] = {}

    http_value = _environment_value(
        *PROXY_ENV_NAMES["http"], env, ignore_uppercase="REQUEST_METHOD" in env
    )
    if http_value is not None:
        result["http"] = http_value

    for key in ("https", "all"):
        value = _environment_value(*PROXY_ENV_NAMES[key], env)
        if value is not None:
            result[key] = value

    no_proxy_value = get_no_proxy_environment(env)
    if no_proxy_value is not None:
        result["no_proxy"] = no_proxy_value

    return result


def no_proxy_matches(
    url: str,
    no_proxy: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return whether ``url`` matches the given ``NO_PROXY`` value.

    When ``no_proxy`` is ``None`` the environment is consulted using the
    lowercase-first rule.  This is the authoritative matcher used by
    :func:`requests.utils.should_bypass_proxies`.
    """
    if no_proxy is None:
        no_proxy = get_no_proxy_environment(environ)
    rules = parse_no_proxy(no_proxy)
    if not rules:
        return False

    target = parse_target(url)
    if target.host is None:
        # URLs without a host (e.g. ``file:///...``) always bypass proxies.
        return True

    return any(rule_matches(rule, target) for rule in rules)


#: Descriptive alias for callers that prefer the verb-first name.
match_no_proxy = no_proxy_matches


def select_environment_proxy(
    url: str,
    no_proxy: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the environment proxy URL selected for ``url``.

    Applies the full precedence chain: ``NO_PROXY`` bypass first, then the
    scheme-specific variable (``http_proxy``/``https_proxy``) and finally
    ``all_proxy``.  Returns ``None`` when the URL should go direct.
    """
    if no_proxy_matches(url, no_proxy, environ):
        return None

    env = read_proxy_environment(environ)
    scheme = parse_target(url).scheme
    if scheme in ("http", "https"):
        return env.get(scheme) or env.get("all")

    # Other schemes (e.g. ftp) honour a scheme-specific variable too.
    if scheme:
        value = _environment_value(
            f"{scheme}_proxy", f"{scheme.upper()}_PROXY", environ
        )
        if value is not None:
            return value
    return env.get("all")
