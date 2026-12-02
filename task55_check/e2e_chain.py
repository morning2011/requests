"""
End-to-end chain verification for task 55 (辰).

Spins up local HTTP servers and a *recording forward proxy* (no external
network) and drives the real ``requests.Session`` call chain to prove:

  1. env proxy is used when the URL is not in NO_PROXY;
  2. a port-specific NO_PROXY entry makes the client connect directly;
  3. a redirect from a proxied origin to a NO_PROXY target switches the
     redirect chain back to a direct connection (the resolve_proxies strip
     fix in Session.rebuild_proxies);
  4. lowercase http_proxy wins over uppercase HTTP_PROXY end-to-end.

Run:  PYTHONPATH=src python3 task55_check/e2e_chain.py
"""

from __future__ import annotations

import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests


class RecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    label = "proxy"
    records: list[str] = []
    lock = threading.Lock()
    redirect_to: str | None = None

    def log_message(self, *args):  # silence stderr
        pass

    def _record(self):
        with self.lock:
            self.records.append(f"{self.command} {self.path}")

    def do_GET(self):
        self._record()
        if (
            self.redirect_to
            and self.path.startswith("http://")
            and "/start" in self.path
        ):
            self.send_response(302)
            self.send_header("Location", self.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = f"via-{self.label}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TargetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    label = "target"
    records: list[str] = []
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_GET(self):
        with self.lock:
            self.records.append(f"{self.command} {self.path}")
        body = f"direct-{self.label}-{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def set_env(**kwargs):
    for key, value in kwargs.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def clear_proxy_env():
    for name in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        os.environ.pop(name, None)


def main() -> int:
    clear_proxy_env()
    failures: list[str] = []

    proxy_server, proxy_port = start_server(RecordingHandler)
    RecordingHandler.records = []

    class OriginHandler(TargetHandler):
        label = "origin"
        records: list[str] = []

    class DirectHandler(TargetHandler):
        label = "direct"
        records: list[str] = []

    origin_server = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    origin_port = origin_server.server_address[1]
    threading.Thread(target=origin_server.serve_forever, daemon=True).start()

    direct_server = ThreadingHTTPServer(("127.0.0.1", 0), DirectHandler)
    direct_port = direct_server.server_address[1]
    threading.Thread(target=direct_server.serve_forever, daemon=True).start()

    proxy_url = f"http://127.0.0.1:{proxy_port}"
    origin_url = f"http://127.0.0.1:{origin_port}"
    direct_url = f"http://127.0.0.1:{direct_port}"

    # --- Scenario 1: env proxy used when not bypassed ---------------------
    RecordingHandler.redirect_to = None
    set_env(http_proxy=proxy_url)
    try:
        resp = requests.get(f"{origin_url}/hello", timeout=10)
        assert resp.status_code == 200
        assert "via-proxy" in resp.text, resp.text
        assert any(
            "/hello" in r and r.startswith("GET http://")
            for r in RecordingHandler.records
        ), RecordingHandler.records
        assert OriginHandler.records == [] and DirectHandler.records == []
        print("PASS 1: proxied request hits recording proxy with absolute-form URI")
    except Exception as exc:
        failures.append(f"scenario 1 failed: {type(exc).__name__}: {exc}")
    finally:
        clear_proxy_env()
        RecordingHandler.records.clear()
        OriginHandler.records.clear()
        DirectHandler.records.clear()

    # --- Scenario 2: port-specific NO_PROXY -> direct --------------------
    set_env(http_proxy=proxy_url, no_proxy=f"127.0.0.1:{direct_port}")
    try:
        resp = requests.get(f"{direct_url}/hello", timeout=10)
        assert resp.status_code == 200
        assert resp.text.startswith("direct-"), resp.text
        assert DirectHandler.records == ["GET /hello"], DirectHandler.records
        assert RecordingHandler.records == [], RecordingHandler.records
        print("PASS 2: NO_PROXY host:port match connects directly")
    except Exception as exc:
        failures.append(f"scenario 2 failed: {type(exc).__name__}: {exc}")
    finally:
        clear_proxy_env()
        RecordingHandler.records.clear()
        DirectHandler.records.clear()

    # --- Scenario 3: redirect proxied origin -> NO_PROXY target -----------
    RecordingHandler.redirect_to = f"{direct_url}/final"
    set_env(http_proxy=proxy_url, no_proxy=f"127.0.0.1:{direct_port}")
    try:
        resp = requests.get(f"{origin_url}/start", timeout=10, allow_redirects=True)
        assert resp.status_code == 200, resp.status_code
        assert resp.text.startswith("direct-"), resp.text
        proxy_hits = [r for r in RecordingHandler.records]
        assert len(proxy_hits) == 1, (
            f"proxy should see exactly one hop, got {proxy_hits}"
        )
        assert f"{origin_url}/start" in proxy_hits[0], proxy_hits
        direct_hits = [r for r in DirectHandler.records if "/final" in r]
        assert direct_hits == ["GET /final"], DirectHandler.records
        assert OriginHandler.records == [], OriginHandler.records
        print("PASS 3: redirect to NO_PROXY target switches chain to direct")
    except Exception as exc:
        failures.append(f"scenario 3 failed: {type(exc).__name__}: {exc}")
    finally:
        clear_proxy_env()
        RecordingHandler.redirect_to = None
        RecordingHandler.records.clear()
        OriginHandler.records.clear()
        DirectHandler.records.clear()

    # --- Scenario 4: lowercase http_proxy beats uppercase HTTP_PROXY ------
    low_records: list[str] = []
    up_records: list[str] = []

    class LowHandler(RecordingHandler):
        label = "low"
        records = low_records

    class UpHandler(RecordingHandler):
        label = "up"
        records = up_records

    low_server2 = ThreadingHTTPServer(("127.0.0.1", 0), LowHandler)
    low_port = low_server2.server_address[1]
    threading.Thread(target=low_server2.serve_forever, daemon=True).start()
    up_server2 = ThreadingHTTPServer(("127.0.0.1", 0), UpHandler)
    up_port = up_server2.server_address[1]
    threading.Thread(target=up_server2.serve_forever, daemon=True).start()

    set_env(
        http_proxy=f"http://127.0.0.1:{low_port}",
        HTTP_PROXY=f"http://127.0.0.1:{up_port}",
    )
    try:
        resp = requests.get(f"{origin_url}/case", timeout=10)
        assert resp.status_code == 200
        assert "via-low" in resp.text, resp.text
        assert len(low_records) == 1 and "/case" in low_records[0], low_records
        assert up_records == [], up_records
        print(
            "PASS 4: lowercase http_proxy takes precedence over HTTP_PROXY end-to-end"
        )
    except Exception as exc:
        failures.append(f"scenario 4 failed: {type(exc).__name__}: {exc}")
    finally:
        clear_proxy_env()
        low_server2.shutdown()
        up_server2.shutdown()
        low_server2.server_close()
        up_server2.server_close()

    proxy_server.shutdown()
    origin_server.shutdown()
    direct_server.shutdown()
    proxy_server.server_close()
    origin_server.server_close()
    direct_server.server_close()

    print()
    if failures:
        print("E2E FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL E2E CHAIN SCENARIOS PASSED (marker 辰)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
