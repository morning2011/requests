"""Regression tests for cross-origin Authorization cleanup on redirect.

The governing contract (task 43, marker 丙):

* A ``Session`` redirect that crosses host *or* scheme (origin change) strips
  the sensitive ``Authorization`` header carried from the previous hop.
* Authentication information that is allowed for the destination origin is
  preserved / re-applied: destinations listed in ``Session.trusted_domains``
  keep the carried header, and destination-scoped credentials (``.netrc``)
  are still re-applied by ``rebuild_auth``.
* Redirect loops keep raising ``TooManyRedirects`` and relative ``Location``
  headers keep resolving against the response URL with stable, historical
  same-origin behavior.

The end-to-end tests use the raw-socket test server so they do not depend on
``pytest-httpbin`` or the network.
"""

from __future__ import annotations

import pytest

import requests
from requests.compat import urlparse
from requests.sessions import SessionRedirectMixin
from tests.testserver.server import Server, consume_socket_content


def _authorization_header(raw_request: bytes) -> bytes | None:
    for line in raw_request.split(b"\r\n"):
        if line.lower().startswith(b"authorization:"):
            return line
    return None


# ---------------------------------------------------------------------------
# Policy unit tests: SessionRedirectMixin.should_strip_auth
# ---------------------------------------------------------------------------


class TestShouldStripAuthCrossOrigin:
    def test_cross_host_strips(self):
        session = requests.Session()
        assert session.should_strip_auth(
            "http://a.example.com/start", "http://b.example.com/end"
        )

    def test_cross_scheme_strips_including_default_upgrade(self):
        session = requests.Session()
        # The historical http://host -> https://host default-port upgrade
        # exception is removed: any scheme change is a cross-origin redirect.
        assert session.should_strip_auth(
            "http://example.com/foo", "https://example.com/bar"
        )
        assert session.should_strip_auth(
            "http://example.com:80/foo", "https://example.com/bar"
        )
        assert session.should_strip_auth(
            "http://example.com/foo", "https://example.com:443/bar"
        )
        assert session.should_strip_auth(
            "https://example.com/foo", "http://example.com/bar"
        )

    def test_cross_scheme_non_default_ports_strip(self):
        session = requests.Session()
        assert session.should_strip_auth(
            "http://example.com:8080/foo", "https://example.com/bar"
        )
        assert session.should_strip_auth(
            "http://example.com/foo", "https://example.com:8443/bar"
        )
        assert session.should_strip_auth(
            "http://example.com:1234/foo", "https://example.com:4321/bar"
        )

    @pytest.mark.parametrize(
        "old_url, new_url",
        (
            ("http://example.com/foo", "http://example.com/bar"),
            ("https://example.com/foo", "https://example.com/bar"),
            ("http://example.com:80/foo", "http://example.com/bar"),
            ("http://example.com/foo", "http://example.com:80/bar"),
            ("https://example.com:443/foo", "https://example.com/bar"),
            ("https://example.com/foo", "https://example.com:443/bar"),
            ("http://example.com:8080/foo", "http://example.com:8080/bar"),
            ("https://example.com:8443/foo", "https://example.com:8443/bar"),
        ),
    )
    def test_same_origin_retains(self, old_url, new_url):
        session = requests.Session()
        assert not session.should_strip_auth(old_url, new_url)

    def test_same_scheme_different_port_strips(self):
        session = requests.Session()
        assert session.should_strip_auth(
            "http://example.com:8080/foo", "http://example.com:9090/bar"
        )
        assert session.should_strip_auth(
            "https://example.com:8443/foo", "https://example.com:9443/bar"
        )

    def test_bare_mixin_without_trusted_domains_attribute(self):
        # Third-party mixins that do not initialise ``trusted_domains`` must
        # keep working through the defensive getattr default.
        class BareRedirectSession(SessionRedirectMixin):
            pass

        mixin = BareRedirectSession()
        assert mixin.should_strip_auth("http://a.example/", "http://b.example/")
        assert not mixin.should_strip_auth("http://a.example/1", "http://a.example/2")


class TestTrustedDomainsAllowlist:
    def test_bare_host_allows_cross_origin(self):
        session = requests.Session()
        session.trusted_domains = ["localhost"]
        assert not session.should_strip_auth(
            "http://127.0.0.1:1234/start", "http://localhost:5678/target"
        )
        assert not session.should_strip_auth(
            "http://localhost/start", "https://localhost/target"
        )

    def test_bare_host_does_not_allow_other_host(self):
        session = requests.Session()
        session.trusted_domains = ["localhost"]
        assert session.should_strip_auth(
            "http://127.0.0.1/start", "http://evil.example.com/target"
        )

    @pytest.mark.parametrize(
        "entry,new_url,allowed",
        (
            ("*.example.com", "https://api.example.com/y", True),
            ("*.example.com", "https://example.com/y", True),
            ("*.example.com", "https://example.com.evil.com/y", False),
            (
                "https://secure.example.com:8443",
                "https://secure.example.com:8443/y",
                True,
            ),
            (
                "https://secure.example.com:8443",
                "https://secure.example.com:443/y",
                False,
            ),
            ("https://secure.example.com:8443", "https://secure.example.com/y", False),
        ),
    )
    def test_pattern_matching(self, entry, new_url, allowed):
        session = requests.Session()
        session.trusted_domains = [entry]
        old_url = "http://old.example.com/start"
        assert session.should_strip_auth(old_url, new_url) is not allowed

    def test_empty_allowlist_is_default_strict(self):
        session = requests.Session()
        assert session.trusted_domains == []
        assert session.should_strip_auth(
            "http://example.com/foo", "https://example.com/bar"
        )

    def test_state_round_trip(self):
        import pickle

        session = requests.Session()
        session.trusted_domains = ["allowed.example", "*.trust.test"]
        restored = pickle.loads(pickle.dumps(session))
        assert restored.trusted_domains == ["allowed.example", "*.trust.test"]
        assert "trusted_domains" in session.__getstate__()


# ---------------------------------------------------------------------------
# End-to-end tests against local raw servers
# ---------------------------------------------------------------------------


def _collector_server(received, requests_to_handle=10):
    def handler(sock):
        request_content = consume_socket_content(sock, timeout=0.4)
        received.append(request_content)
        body = b"OK"
        sock.send(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        return request_content

    return Server(handler, host="127.0.0.1", requests_to_handle=requests_to_handle)


def _redirector_server(location_for, hits, requests_to_handle=10):
    def handler(sock):
        request_content = consume_socket_content(sock, timeout=0.4)
        hits.append(request_content)
        location = location_for(request_content, len(hits))
        sock.send(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: " + location + b"\r\n"
            b"Content-Length: 0\r\n"
            b"Connection: close\r\n\r\n"
        )
        return request_content

    return Server(handler, host="127.0.0.1", requests_to_handle=requests_to_handle)


def test_cross_host_redirect_strips_authorization():
    received: list[bytes] = []
    hits: list[bytes] = []
    collector = _collector_server(received, requests_to_handle=1)
    redirector = _redirector_server(
        lambda _data, _n: f"http://localhost:{collector.port}/target".encode(),
        hits,
        requests_to_handle=1,
    )

    with collector, redirector:
        response = requests.get(
            f"http://127.0.0.1:{redirector.port}/start",
            headers={"Authorization": "Bearer SECRET-CROSS-HOST"},
            timeout=10,
        )

    assert response.status_code == 200
    assert len(response.history) == 1
    # The original hop carried the credential...
    assert _authorization_header(hits[0]) == b"Authorization: Bearer SECRET-CROSS-HOST"
    # ...but it never reached the cross-host destination.
    assert received and all(_authorization_header(raw) is None for raw in received)
    assert "Authorization" not in response.request.headers


def test_relative_location_keeps_authorization_and_history():
    requests_seen: list[bytes] = []

    def handler(sock):
        request_content = consume_socket_content(sock, timeout=0.4)
        requests_seen.append(request_content)
        if request_content.split(b"\r\n", 1)[0].startswith(b"GET /start"):
            sock.send(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: /final\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
        else:
            body = b"FINAL"
            sock.send(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
        return request_content

    server = Server(handler, host="127.0.0.1", requests_to_handle=2)
    with server:
        response = requests.get(
            f"http://127.0.0.1:{server.port}/start",
            headers={"Authorization": "Bearer RELATIVE-KEEP"},
            timeout=10,
        )

    assert response.status_code == 200
    assert len(requests_seen) == 2
    assert _authorization_header(requests_seen[1]) == (
        b"Authorization: Bearer RELATIVE-KEEP"
    )
    assert response.request.headers["Authorization"] == "Bearer RELATIVE-KEEP"


def test_redirect_loop_still_raises_too_many_redirects():
    hits: list[bytes] = []

    def handler(sock):
        request_content = consume_socket_content(sock, timeout=0.4)
        hits.append(request_content)
        sock.send(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: /loop\r\n"
            b"Content-Length: 0\r\n"
            b"Connection: close\r\n\r\n"
        )
        return request_content

    server = Server(handler, host="127.0.0.1", requests_to_handle=100)
    with server:
        session = requests.Session()
        session.max_redirects = 4
        with pytest.raises(requests.TooManyRedirects) as exc_info:
            session.get(
                f"http://127.0.0.1:{server.port}/loop",
                headers={"Authorization": "Bearer LOOP-SECRET"},
                timeout=10,
            )

    assert exc_info.value.response is not None
    # Initial request plus at most max_redirects follow-ups.
    assert len(hits) <= session.max_redirects + 1


def test_trusted_domain_preserves_authorization_across_host():
    received: list[bytes] = []
    collector = _collector_server(received, requests_to_handle=1)
    redirector = _redirector_server(
        lambda _data, _n: f"http://localhost:{collector.port}/allowed".encode(),
        [],
        requests_to_handle=1,
    )

    with collector, redirector:
        session = requests.Session()
        session.trusted_domains = ["localhost"]
        response = session.get(
            f"http://127.0.0.1:{redirector.port}/start",
            headers={"Authorization": "Bearer ALLOWED-TOKEN"},
            timeout=10,
        )

    assert response.status_code == 200
    assert any(
        _authorization_header(raw) == b"Authorization: Bearer ALLOWED-TOKEN"
        for raw in received
    )


def test_netrc_credentials_for_destination_are_reapplied(monkeypatch):
    received: list[bytes] = []
    collector = _collector_server(received, requests_to_handle=1)
    redirector = _redirector_server(
        lambda _data, _n: f"http://localhost:{collector.port}/netrc".encode(),
        [],
        requests_to_handle=1,
    )

    def fake_netrc_auth(url):
        if urlparse(url).hostname == "localhost":
            return ("netrcuser", "netrcpass")
        return None

    monkeypatch.setattr(requests.sessions, "get_netrc_auth", fake_netrc_auth)

    with collector, redirector:
        response = requests.get(
            f"http://127.0.0.1:{redirector.port}/start",
            headers={"Authorization": "Bearer ORIGINAL-SECRET"},
            timeout=10,
        )

    assert response.status_code == 200
    target_auth = [_authorization_header(raw) for raw in received]
    assert all(auth is None or b"ORIGINAL-SECRET" not in auth for auth in target_auth)
    assert any(
        auth == b"Authorization: Basic bmV0cmN1c2VyOm5ldHJjcGFzcw=="
        for auth in target_auth
    )


def test_resolve_redirects_generator_cancellation_is_clean():
    requests_seen: list[bytes] = []

    def handler(sock):
        request_content = consume_socket_content(sock, timeout=0.4)
        requests_seen.append(request_content)
        if request_content.split(b"\r\n", 1)[0].startswith(b"GET /start"):
            sock.send(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: /next\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
        else:
            body = b"DONE"
            sock.send(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
        return request_content

    server = Server(handler, host="127.0.0.1", requests_to_handle=4)
    with server:
        session = requests.Session()
        prepared = requests.Request(
            "GET",
            f"http://127.0.0.1:{server.port}/start",
            headers={"Authorization": "Bearer CANCEL"},
        ).prepare()
        first_response = session.send(prepared, allow_redirects=False)
        generator = session.resolve_redirects(first_response, prepared)
        redirected = next(generator)
        assert redirected.status_code == 200
        # Cancelling the generator (e.g. consumer breaks out of the loop) must
        # not leave the chain in a broken state.
        generator.close()

        follow_up = session.get(
            f"http://127.0.0.1:{server.port}/start",
            headers={"Authorization": "Bearer AFTER-CLOSE"},
            timeout=10,
        )

    assert follow_up.status_code == 200
    assert follow_up.request.headers["Authorization"] == "Bearer AFTER-CLOSE"


def test_response_next_prepared_request_is_stripped_cross_origin():
    received: list[bytes] = []
    # The next request is only built by Response.next() and never sent, so the
    # collector only needs to contribute its bound port to the Location URL.
    collector = _collector_server(received, requests_to_handle=0)
    redirector = _redirector_server(
        lambda _data, _n: f"http://localhost:{collector.port}/y".encode(),
        [],
        requests_to_handle=1,
    )

    with collector, redirector:
        session = requests.Session()
        response = session.get(
            f"http://127.0.0.1:{redirector.port}/start",
            headers={"Authorization": "Bearer NEXT-CHAIN"},
            allow_redirects=False,
            timeout=10,
        )
        next_request = response.next

    assert isinstance(next_request, requests.PreparedRequest)
    assert "Authorization" not in next_request.headers
    assert next_request.url == f"http://localhost:{collector.port}/y"
