import email.utils
import select
import socket
import ssl
import threading
from dataclasses import dataclass, field


def consume_socket_content(sock, timeout=0.5):
    chunks = 65536
    content = b""

    while True:
        more_to_read = select.select([sock], [], [], timeout)[0]
        if not more_to_read:
            break

        new_content = sock.recv(chunks)
        if not new_content:
            break

        content += new_content

    return content


class Server(threading.Thread):
    """Dummy server using for unit testing"""

    WAIT_EVENT_TIMEOUT = 5

    def __init__(
        self,
        handler=None,
        host="localhost",
        port=0,
        requests_to_handle=1,
        wait_to_close_event=None,
    ):
        super().__init__()

        self.handler = handler or consume_socket_content
        self.handler_results = []

        self.host = host
        self.port = port
        self.requests_to_handle = requests_to_handle

        self.wait_to_close_event = wait_to_close_event
        self.ready_event = threading.Event()
        self.stop_event = threading.Event()

    @classmethod
    def text_response_server(cls, text, request_timeout=0.5, **kwargs):
        def text_response_handler(sock):
            request_content = consume_socket_content(sock, timeout=request_timeout)
            sock.send(text.encode("utf-8"))

            return request_content

        return Server(text_response_handler, **kwargs)

    @classmethod
    def basic_response_server(cls, **kwargs):
        return cls.text_response_server(
            "HTTP/1.1 200 OK\r\n" + "Content-Length: 0\r\n\r\n", **kwargs
        )

    def run(self):
        try:
            self.server_sock = self._create_socket_and_bind()
            # in case self.port = 0
            self.port = self.server_sock.getsockname()[1]
            self.ready_event.set()
            self._handle_requests()

            if self.wait_to_close_event:
                self.wait_to_close_event.wait(self.WAIT_EVENT_TIMEOUT)
        finally:
            self.ready_event.set()  # just in case of exception
            self._close_server_sock_ignore_errors()
            self.stop_event.set()

    def _create_socket_and_bind(self):
        sock = socket.socket()
        sock.bind((self.host, self.port))
        sock.listen()
        return sock

    def _close_server_sock_ignore_errors(self):
        try:
            self.server_sock.close()
        except OSError:
            pass

    def _handle_requests(self):
        for _ in range(self.requests_to_handle):
            sock = self._accept_connection()
            if not sock:
                break

            handler_result = self.handler(sock)

            self.handler_results.append(handler_result)
            sock.close()

    def _accept_connection(self):
        try:
            ready, _, _ = select.select(
                [self.server_sock], [], [], self.WAIT_EVENT_TIMEOUT
            )
            if not ready:
                return None

            return self.server_sock.accept()[0]
        except OSError:
            return None

    def __enter__(self):
        self.start()
        if not self.ready_event.wait(self.WAIT_EVENT_TIMEOUT):
            raise RuntimeError("Timeout waiting for server to be ready.")
        return self.host, self.port

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.stop_event.wait(self.WAIT_EVENT_TIMEOUT)
        else:
            if self.wait_to_close_event:
                # avoid server from waiting for event timeouts
                # if an exception is found in the main thread
                self.wait_to_close_event.set()

        # ensure server thread doesn't get stuck waiting for connections
        self._close_server_sock_ignore_errors()
        self.join()
        return False  # allow exceptions to propagate


class TLSServer(Server):
    def __init__(
        self,
        *,
        handler=None,
        host="localhost",
        port=0,
        requests_to_handle=1,
        wait_to_close_event=None,
        cert_chain=None,
        keyfile=None,
        mutual_tls=False,
        cacert=None,
    ):
        super().__init__(
            handler=handler,
            host=host,
            port=port,
            requests_to_handle=requests_to_handle,
            wait_to_close_event=wait_to_close_event,
        )
        self.cert_chain = cert_chain
        self.keyfile = keyfile
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_context.load_cert_chain(self.cert_chain, keyfile=self.keyfile)
        self.mutual_tls = mutual_tls
        self.cacert = cacert
        if mutual_tls:
            # For simplicity, we're going to assume that the client cert is
            # issued by the same CA as our Server certificate
            self.ssl_context.verify_mode = ssl.CERT_OPTIONAL
            self.ssl_context.load_verify_locations(self.cacert)

    def _create_socket_and_bind(self):
        sock = socket.socket()
        sock = self.ssl_context.wrap_socket(sock, server_side=True)
        sock.bind((self.host, self.port))
        sock.listen()
        return sock


# ---------------------------------------------------------------------------
# Retry / Retry-After test infrastructure
# ---------------------------------------------------------------------------

#: Reason phrases for the status codes used by the retry helpers.
_RETRY_REASON_PHRASES = {
    200: "OK",
    404: "Not Found",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


@dataclass
class RecordedRequest:
    """A single HTTP request observed by :class:`RetryAfterHandler`."""

    method: str
    target: str
    version: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    def header(self, name):
        """Return the first header value matching ``name`` (case-insensitive)."""
        wanted = name.lower()
        for key, value in self.headers:
            if key.lower() == wanted:
                return value
        return None


def read_http_request(sock, timeout=0.25, stop_event=None, max_bytes=1 << 20):
    """Read one complete HTTP/1.x request from ``sock``.

    Unlike :func:`consume_socket_content`, this parses the request framing
    (request line, headers and ``Content-Length`` body) so a keep-alive
    connection can carry several retry requests without waiting for an
    idle timeout after each one.

    Returns a :class:`RecordedRequest`, or ``None`` when the peer closes the
    connection, the buffer exceeds ``max_bytes`` or ``stop_event`` is set.
    The function keeps waiting across ``select`` timeouts so a client that
    sleeps between retries does not cause a spurious close.
    """
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        if stop_event is not None and stop_event.is_set():
            return None
        ready, _, _ = select.select([sock], [], [], timeout)
        if not ready:
            continue
        chunk = sock.recv(65536)
        if not chunk:
            return None
        buffer += chunk
        if len(buffer) > max_bytes:
            return None

    header_blob, _, rest = buffer.partition(b"\r\n\r\n")
    lines = header_blob.split(b"\r\n")
    request_line = lines[0].decode("ascii", errors="replace")
    line_parts = request_line.split(" ")
    if len(line_parts) < 3:
        return None
    method, target, version = line_parts[0], line_parts[1], line_parts[2]

    headers: list[tuple[str, str]] = []
    content_length = 0
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.partition(b":")
        name_text = name.strip().decode("ascii", errors="replace")
        value_text = value.strip().decode("ascii", errors="replace")
        headers.append((name_text, value_text))
        if name_text.lower() == "content-length":
            try:
                content_length = int(value_text)
            except ValueError:
                content_length = 0

    body = rest
    while len(body) < content_length:
        if stop_event is not None and stop_event.is_set():
            return None
        ready, _, _ = select.select([sock], [], [], timeout)
        if not ready:
            continue
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk

    if content_length:
        body = body[:content_length]

    return RecordedRequest(
        method=method,
        target=target,
        version=version,
        headers=headers,
        body=body,
    )


def build_retry_response(
    status=503,
    retry_after=None,
    *,
    retry_after_kind="seconds",
    body=b"",
    extra_headers=None,
    reason=None,
):
    """Render a raw HTTP/1.1 response bytes object with a ``Retry-After``.

    ``retry_after_kind`` controls how ``retry_after`` is interpreted:

    * ``"seconds"``: an int/float or numeric string rendered as delta-seconds;
    * ``"date"``: an epoch-seconds number or :class:`datetime.datetime`
      rendered as an HTTP-date (GMT);
    * ``"raw"``: the string is emitted verbatim (useful for malformed or
      fixed-date headers in tests).

    The response always carries ``Content-Length`` and ``Connection:
    keep-alive`` so urllib3 can reuse the connection for retries.
    """
    headers: list[tuple[str, str]] = []

    if retry_after is not None:
        if retry_after_kind == "seconds":
            if isinstance(retry_after, bool):
                rendered = str(int(retry_after))
            elif isinstance(retry_after, (int, float)):
                rendered = (
                    str(int(retry_after))
                    if float(retry_after).is_integer()
                    else str(retry_after)
                )
            else:
                rendered = str(retry_after)
        elif retry_after_kind == "date":
            if hasattr(retry_after, "timestamp"):
                timestamp = retry_after.timestamp()
            else:
                timestamp = float(retry_after)
            rendered = email.utils.formatdate(timestamp, usegmt=True)
        elif retry_after_kind == "raw":
            rendered = str(retry_after)
        else:
            raise ValueError(f"Unknown retry_after_kind: {retry_after_kind!r}")
        headers.append(("Retry-After", rendered))

    if extra_headers:
        headers.extend(extra_headers)

    reason_phrase = reason or _RETRY_REASON_PHRASES.get(status, "OK")
    response = f"HTTP/1.1 {status} {reason_phrase}\r\n".encode("ascii")
    for name, value in headers:
        response += f"{name}: {value}\r\n".encode("ascii")
    response += f"Content-Length: {len(body)}\r\n".encode("ascii")
    response += b"Connection: keep-alive\r\n\r\n"
    response += body
    return response


class RetryAfterHandler:
    """Stateful socket handler for local retry/Retry-After scenarios.

    Answers the first ``failures`` requests with ``status`` plus a
    ``Retry-After`` header (delta-seconds or HTTP-date) and every request
    afterwards with ``success_status``.  All observed requests are recorded
    on :attr:`requests` for assertions on method, path, headers and count.

    The handler serves multiple requests on a single keep-alive connection
    and honours ``stop_event`` so the surrounding :class:`Server` shuts down
    promptly when the test is done.
    """

    def __init__(
        self,
        *,
        failures=2,
        status=503,
        retry_after=1,
        retry_after_kind="seconds",
        success_status=200,
        success_body=b"ok",
        extra_headers=None,
        stop_event=None,
    ):
        self.failures = failures
        self.status = status
        self.retry_after = retry_after
        self.retry_after_kind = retry_after_kind
        self.success_status = success_status
        self.success_body = success_body
        self.extra_headers = extra_headers or []
        self.stop_event = stop_event

        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        self._count = 0

    @property
    def request_count(self):
        """Number of requests observed so far."""
        with self._lock:
            return self._count

    def response_for(self, ordinal, request=None):
        """Return the raw response for the 0-based ``ordinal`` request."""
        if ordinal < self.failures:
            response = build_retry_response(
                status=self.status,
                retry_after=self.retry_after,
                retry_after_kind=self.retry_after_kind,
                extra_headers=self.extra_headers,
            )
        else:
            response = build_retry_response(
                status=self.success_status,
                body=self.success_body,
                extra_headers=self.extra_headers,
            )

        # HEAD responses must not carry a message body (RFC 9110).
        if request is not None and request.method.upper() == "HEAD":
            head, _, _ = response.partition(b"\r\n\r\n")
            response = head + b"\r\n\r\n"
        return response

    def __call__(self, sock):
        while True:
            request = read_http_request(sock, stop_event=self.stop_event)
            if request is None:
                return

            with self._lock:
                self._count += 1
                ordinal = self._count - 1
                self.requests.append(request)
                response = self.response_for(ordinal, request)

            try:
                sock.sendall(response)
            except OSError:
                return
