"""
Task 55 (辰) verification matrix.

This directory is NOT part of the shipped test suite; it exercises the
delivery criterion end-to-end through the public entry points:

  * requests.utils.should_bypass_proxies
  * requests.utils.get_environ_proxies
  * requests.utils.resolve_proxies
  * requests.Session.rebuild_proxies / merge_environment_settings

Run with:  PYTHONPATH=src python3 -m pytest task55_check/test_proxy_matrix.py -q
"""

from __future__ import annotations

import pytest

import requests
from requests.models import PreparedRequest
from requests.utils import (
    get_environ_proxies,
    no_proxy_matches,
    parse_no_proxy,
    resolve_proxies,
    should_bypass_proxies,
)

# ---------------------------------------------------------------------------
# The delivery criterion truth table: case / port / IPv6 / wildcard.
# Each row: (no_proxy value, url, expected bypass)
# ---------------------------------------------------------------------------
MATRIX = [
    # --- plain domains and label boundaries (pinned repo behaviour) ---
    ("example.com", "http://example.com/", True),
    ("example.com", "http://www.example.com/", True),
    ("example.com", "http://a.b.example.com/", True),
    ("example.com", "http://notexample.com/", False),
    ("localhost", "http://prelocalhost/", False),
    (".d.o.t", "http://foo.d.o.t/", True),
    (".d.o.t", "http://d.o.t/", True),
    # --- case insensitivity of entries and hosts ---
    ("EXAMPLE.COM", "http://example.com/", True),
    ("example.com", "http://EXAMPLE.COM/", True),
    ("Example.COM:8080", "http://example.com:8080/", True),
    ("EXAMPLE.COM:8080", "http://WWW.Example.COM:8080/", True),
    # --- ports in NO_PROXY entries ---
    ("example.com:8080", "http://example.com:8080/", True),
    ("example.com:8080", "http://www.example.com:8080/", True),
    ("example.com:8080", "http://example.com:5000/", False),
    ("example.com:8080", "http://example.com/", False),
    ("example.com:80", "http://example.com/", True),
    ("example.com:80", "http://example.com:80/", True),
    ("example.com:443", "https://example.com/", True),
    ("example.com:443", "https://example.com:443/", True),
    ("example.com:443", "http://example.com/", False),
    ("anotherdomain.com", "http://anotherdomain.com:8888/", True),
    # the pinned domain-boundary set from tests/test_utils.py
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://localhost/",
        True,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://anotherdomain.com:8888/",
        True,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://www.newdomain.com:1234/",
        True,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://foo.d.o.t/",
        True,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://d.o.t/",
        True,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://prelocalhost/",
        False,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://newdomain.com/",
        False,
    ),
    (
        "localhost, anotherdomain.com, newdomain.com:1234, .d.o.t",
        "http://newdomain.com:1235/",
        False,
    ),
    # --- IPv4 exact / port / CIDR (includes PR #7586 regression cases) ---
    ("192.168.0.1", "http://192.168.0.1:5000/", True),
    ("192.168.0.1:5000", "http://192.168.0.1:5000/", True),
    ("192.168.0.1:5000", "http://192.168.0.1:5001/", False),
    ("127.0.0.1:8080", "http://127.0.0.1:8080/", True),
    ("127.0.0.1:8080", "http://127.0.0.1/", False),
    ("127.0.0.1:80", "http://127.0.0.1/", True),
    ("192.168.0.0/24", "http://192.168.0.1:5000/", True),
    ("192.168.0.0/24", "http://192.168.1.1:5000/", False),
    ("172.16.1.1", "http://172.16.1.1:5000/", True),
    # --- IPv6 bare / bracketed / port / CIDR ---
    ("::1", "http://[::1]/", True),
    ("[::1]", "http://[::1]/", True),
    ("[::1]:8080", "http://[::1]:8080/", True),
    ("[::1]:8080", "http://[::1]/", False),
    ("2001:db8::10", "http://[2001:db8::10]/", True),
    ("[2001:db8::10]", "http://[2001:db8::10]/", True),
    ("2001:db8::/48", "http://[2001:db8::10]/", True),
    ("fe80::/10", "http://[fe80::1]/", True),
    ("fe80::/10", "http://[2001:db8::1]/", False),
    ("10.0.0.0/8", "http://[::1]/", False),
    # bare multi-colon entry is an IPv6 address, not host:port
    ("::1:8080", "http://[::1:8080]/", True),
    ("::1:8080", "http://[::1]:8080/", False),
    # --- wildcard domains ---
    ("*.example.com", "http://www.example.com/", True),
    ("*.example.com", "http://a.b.example.com/", True),
    ("*.example.com", "http://example.com/", True),
    ("*.example.com", "http://notexample.com/", False),
    ("*.example.com", "http://example.com.evil.com/", False),
    ("*example.com", "http://example.com/", True),
    ("*example.com", "http://www.example.com/", True),
    ("example.*", "http://example.com/", True),
    ("*", "http://anything.example/", True),
    ("*", "https://any.host:8443/", True),
    ("*:8080", "http://any.host:8080/", True),
    ("*:8080", "http://any.host/", False),
    # --- trailing dots / spaces / empty items / malformed entries ---
    ("example.com.", "http://example.com/", True),
    ("example.com", "http://example.com./", True),
    (" example.com , other.test ", "http://other.test/", True),
    ("other.test,,example.com", "http://example.com/", True),
    ("not a list", "http://example.com/", False),
    ("bad[::1", "http://[::1]/", False),
    ("", "http://example.com/", False),
]


@pytest.mark.parametrize("no_proxy,url,expected", MATRIX)
def test_no_proxy_matrix(no_proxy, url, expected):
    assert should_bypass_proxies(url, no_proxy=no_proxy) is expected
    assert no_proxy_matches(url, no_proxy) is expected


def test_parse_no_proxy_rule_kinds():
    rules = parse_no_proxy("*.a.com:8080, 10.0.0.0/8, ::1, [::2]:9000, *")
    kinds = [r.kind for r in rules]
    assert kinds == ["wildcard", "cidr", "ip", "ip", "all"]
    wildcard = rules[0]
    assert wildcard.pattern == "*.a.com" and wildcard.port == 8080
    assert rules[3].pattern == "::2" and rules[3].port == 9000


def test_hostname_none_always_bypasses():
    assert should_bypass_proxies("file:///etc/hosts", no_proxy=None) is True


@pytest.mark.parametrize("bad_url", ("http://[192.0.2.1]/", "http://[::1", "not-a-url"))
def test_malformed_url_boundary_does_not_raise(bad_url):
    # The matching boundary must return a boolean instead of escaping.
    result = should_bypass_proxies(bad_url, no_proxy="example.com")
    assert isinstance(result, bool)


def test_explicit_no_proxy_argument_overrides_environ(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "env-only.example")
    monkeypatch.setenv("no_proxy", "env-lower.example")
    # explicit argument wins entirely for the matcher
    assert should_bypass_proxies("http://explicit.example/", "explicit.example")
    assert not should_bypass_proxies("http://env-lower.example/", "explicit.example")


def test_lowercase_no_proxy_wins_over_uppercase(monkeypatch):
    monkeypatch.setenv("no_proxy", "lower.example")
    monkeypatch.setenv("NO_PROXY", "upper.example")
    assert should_bypass_proxies("http://lower.example/", None) is True
    assert should_bypass_proxies("http://upper.example/", None) is False


def test_empty_lowercase_no_proxy_falls_back_to_uppercase(monkeypatch):
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "upper.example")
    assert should_bypass_proxies("http://upper.example/", None) is True


def test_proxy_env_case_priority_through_get_environ_proxies(monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("http_proxy", "http://lower-proxy:1")
    monkeypatch.setenv("HTTP_PROXY", "http://upper-proxy:2")
    proxies = get_environ_proxies("http://example.com/")
    assert proxies["http"] == "http://lower-proxy:1"


def test_scheme_specific_beats_all_proxy(monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("https_proxy", "http://https-proxy:1")
    monkeypatch.setenv("all_proxy", "http://all-proxy:2")
    prep = PreparedRequest()
    prep.prepare(method="GET", url="https://example.com/")
    resolved = resolve_proxies(prep, {}, trust_env=True)
    assert resolved["https"] == "http://https-proxy:1"

    prep_http = PreparedRequest()
    prep_http.prepare(method="GET", url="http://example.com/")
    resolved_http = resolve_proxies(prep_http, {}, trust_env=True)
    assert resolved_http["http"] == "http://all-proxy:2"


def test_no_proxy_strips_carried_proxies_in_redirect_chain(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1:5000")
    prep = PreparedRequest()
    prep.prepare(method="GET", url="http://127.0.0.1:5000/")
    carried = {
        "http": "http://env-proxy:3128",
        "https": "http://env-proxy:3128",
        "no": "127.0.0.1:5000",
    }
    # resolve_proxies is the redirect-chain chokepoint used by
    # Session.rebuild_proxies.
    assert resolve_proxies(prep, carried, trust_env=True) == {}

    session = requests.Session()
    rebuilt = session.rebuild_proxies(prep, carried)
    assert rebuilt == {}
    assert "Proxy-Authorization" not in prep.headers


def test_trust_env_false_ignores_no_proxy(monkeypatch):
    monkeypatch.setenv("no_proxy", "example.com")
    prep = PreparedRequest()
    prep.prepare(method="GET", url="http://example.com/")
    carried = {"http": "http://explicit:3128"}
    assert resolve_proxies(prep, carried, trust_env=False) == carried


def test_session_merge_honors_session_no_proxy(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://env-proxy:3128")
    session = requests.Session()
    session.proxies["no_proxy"] = "127.0.0.1"
    settings = session.merge_environment_settings(
        "http://127.0.0.1:9000/", {}, False, True, None
    )
    assert "http" not in settings["proxies"]
