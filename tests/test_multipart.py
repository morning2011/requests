"""Regression coverage for multipart/form-data iteration and Content-Length.

These tests pin the observable contract of the request transaction
lifecycle (``requests.Request`` -> ``PreparedRequest`` -> bytes on the
wire) for payloads that combine the cases called out in the regression
brief:

* file-like streams used as multipart values (binary and UTF-8 text
  payloads),
* repeated field names, for both ordinary fields and file fields,
* non-ASCII field values and non-ASCII filenames (emitted as UTF-8).

The assertions observe results rather than internal call counts: the
boundary shared by the ``Content-Type`` header and the body delimiters,
the ordered sequence of parsed parts, the decoded part payloads, the
``Content-Length`` header against the actual encoded byte count, and
the exact bytes a loopback socket server receives -- including across a
307 redirect that copies the prepared request.

The production implementation is not modified to satisfy these tests.
"""

from __future__ import annotations

import io
import re
import threading
from dataclasses import dataclass

import pytest
import urllib3.filepost

import requests

from .testserver.server import Server

# A fixed boundary makes the golden-body test deterministic; the other
# tests parse the randomly generated boundary out of the Content-Type
# header, exactly as a recipient would.
PINNED_BOUNDARY = "requests-multipart-regression-boundary-7f3a9c2e"

URL = "http://multipart-regression.example/upload"

UNICODE_FIELD_VALUE = "第一条字段 ☃️"  # "第一条字段 ☃️"
NON_ASCII_FILENAME = "数据报告-çafé-\U0001f4c4.txt"  # 数据报告-çafé-📄.txt
UNICODE_FILE_NAME = "café-文件.bin"

FILE_PAYLOAD_REPORT = b"multipart file stream payload\n" * 4
FILE_PAYLOAD_BINARY = bytes(range(256))
FILE_PAYLOAD_PLAIN = b"third duplicate-name upload body"


@dataclass(frozen=True)
class ParsedPart:
    """One multipart part as observed from encoded wire bytes."""

    name: str
    filename: str | None
    content_type: str | None
    payload: bytes


def boundary_from_content_type(content_type: str) -> str:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    assert match is not None, f"no boundary parameter in Content-Type: {content_type!r}"
    return (match.group(1) or match.group(2)).strip()


def _header_parameter(disposition: str, parameter: str) -> str | None:
    match = re.search(rf'{re.escape(parameter)}="([^"]*)"', disposition)
    return match.group(1) if match else None


def parse_multipart_body(body: bytes, content_type: str) -> list[ParsedPart]:
    """Parse an encoded multipart body into ordered :class:`ParsedPart`.

    A small recipient-side parser used only by the tests; it does not
    reuse requests' or urllib3's encoder, so a shared encoding mistake
    cannot make the oracle agree with the implementation.
    """
    boundary = boundary_from_content_type(content_type).encode("ascii")
    delimiter = b"--" + boundary
    parts: list[ParsedPart] = []

    for block in body.split(delimiter)[1:]:
        if block.startswith(b"--"):
            # Closing delimiter: "--<boundary>--\r\n".
            break
        if block.startswith(b"\r\n"):
            block = block[2:]

        header_blob, _, payload = block.partition(b"\r\n\r\n")
        if payload.endswith(b"\r\n"):
            # The CRLF that terminates the part data before the next delimiter.
            payload = payload[:-2]

        raw_headers: dict[str, bytes] = {}
        for line in header_blob.split(b"\r\n"):
            if b":" not in line:
                continue
            name, value = line.split(b":", 1)
            raw_headers[name.decode("ascii").strip().lower()] = value.strip()

        disposition = raw_headers.get("content-disposition", b"").decode("utf-8")
        name = _header_parameter(disposition, "name")
        assert name is not None, "multipart part is missing its name parameter"
        filename = _header_parameter(disposition, "filename")
        raw_content_type = raw_headers.get("content-type")
        content_type = (
            raw_content_type.decode("utf-8") if raw_content_type is not None else None
        )
        parts.append(
            ParsedPart(
                name=name,
                filename=filename,
                content_type=content_type,
                payload=payload,
            )
        )

    return parts


def render_expected_body(boundary: str, parts: list[ParsedPart]) -> bytes:
    """Independent reference rendering of the multipart wire framing."""
    boundary_bytes = boundary.encode("ascii")
    chunks: list[bytes] = []
    for part in parts:
        chunks.append(b"--" + boundary_bytes + b"\r\n")
        disposition = f'Content-Disposition: form-data; name="{part.name}"'
        if part.filename is not None:
            disposition += f'; filename="{part.filename}"'
        chunks.append(disposition.encode("utf-8") + b"\r\n")
        if part.content_type is not None:
            chunks.append(f"Content-Type: {part.content_type}\r\n".encode("ascii"))
        chunks.append(b"\r\n")
        chunks.append(part.payload)
        chunks.append(b"\r\n")
    chunks.append(b"--" + boundary_bytes + b"--\r\n")
    return b"".join(chunks)


def canonical_scenario():
    """Build the combined fixture (streams + duplicate fields + unicode names).

    Returns ``(data, files, streams, expected_parts)`` where the streams
    are the exact file-like objects handed to the request so tests can
    observe their lifecycle state.
    """
    report_stream = io.BytesIO(FILE_PAYLOAD_REPORT)
    binary_stream = io.BytesIO(FILE_PAYLOAD_BINARY)
    plain_stream = io.BytesIO(FILE_PAYLOAD_PLAIN)

    data = [
        ("note", UNICODE_FIELD_VALUE),
        ("note", "duplicate-note"),
        ("ascii", "ok"),
    ]
    files = [
        ("upload", (NON_ASCII_FILENAME, report_stream, "text/plain")),
        ("note", (UNICODE_FILE_NAME, binary_stream, "application/octet-stream")),
        ("upload", ("plain.txt", plain_stream)),
    ]
    expected = [
        ParsedPart("note", None, None, UNICODE_FIELD_VALUE.encode("utf-8")),
        ParsedPart("note", None, None, b"duplicate-note"),
        ParsedPart("ascii", None, None, b"ok"),
        ParsedPart("upload", NON_ASCII_FILENAME, "text/plain", FILE_PAYLOAD_REPORT),
        ParsedPart(
            "note",
            UNICODE_FILE_NAME,
            "application/octet-stream",
            FILE_PAYLOAD_BINARY,
        ),
        ParsedPart("upload", "plain.txt", None, FILE_PAYLOAD_PLAIN),
    ]
    return data, files, [report_stream, binary_stream, plain_stream], expected


def prepare_canonical() -> tuple[requests.PreparedRequest, list[ParsedPart]]:
    data, files, _streams, expected = canonical_scenario()
    prepared = requests.Request("POST", URL, data=data, files=files).prepare()
    return prepared, expected


def read_full_http_request(sock) -> bytes:
    """Read one HTTP/1.1 request, honoring its Content-Length framing."""
    sock.settimeout(5.0)
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(65536)
        if not chunk:
            return buffer
        buffer += chunk

    header_block, _, body = buffer.partition(b"\r\n\r\n")
    content_length = 0
    for line in header_block.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            content_length = int(line.split(b":", 1)[1].strip())
            break

    while len(body) < content_length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk

    return header_block + b"\r\n\r\n" + body[:content_length]


def echo_raw_request_handler(sock) -> bytes:
    request_bytes = read_full_http_request(sock)
    response = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: " + str(len(request_bytes)).encode("ascii") + b"\r\n"
        b"Connection: close\r\n\r\n" + request_bytes
    )
    sock.sendall(response)
    return request_bytes


class TestMultipartIterationAndContentLength:
    """Regression suite for the multipart transaction lifecycle."""

    def test_canonical_fixture_has_stable_boundaries_order_and_parts(self):
        prepared, expected = prepare_canonical()
        content_type = prepared.headers["Content-Type"]
        boundary = boundary_from_content_type(content_type)
        body = prepared.body

        assert isinstance(body, bytes)
        # The boundary advertised in the header is the one framing the body.
        assert content_type == f"multipart/form-data; boundary={boundary}"
        assert body.startswith(f"--{boundary}\r\n".encode("ascii"))
        assert body.endswith(f"--{boundary}--\r\n".encode("ascii"))
        # One delimiter per part plus the closing delimiter.
        assert body.count(b"--" + boundary.encode("ascii")) == len(expected) + 1

        # Iteration order, names, filenames, content types and payloads all
        # match the order in which the fields/files were supplied.
        assert parse_multipart_body(body, content_type) == expected

        # Non-ASCII filenames survive as UTF-8 bytes in the header block.
        assert f'filename="{NON_ASCII_FILENAME}"'.encode() in body
        assert f'filename="{UNICODE_FILE_NAME}"'.encode() in body

    def test_content_length_is_the_exact_encoded_byte_count(self):
        prepared, _expected = prepare_canonical()
        assert prepared.headers["Content-Length"] == str(len(prepared.body))
        assert prepared.headers["Content-Length"].isdigit()

    def test_pinned_boundary_matches_independently_rendered_golden_body(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        data, files, _streams, expected = canonical_scenario()
        monkeypatch.setattr(
            urllib3.filepost, "choose_boundary", lambda: PINNED_BOUNDARY
        )

        prepared = requests.Request("POST", URL, data=data, files=files).prepare()
        golden = render_expected_body(PINNED_BOUNDARY, expected)

        assert prepared.body == golden
        assert prepared.headers["Content-Type"] == (
            f"multipart/form-data; boundary={PINNED_BOUNDARY}"
        )
        assert prepared.headers["Content-Length"] == str(len(golden))

    @pytest.mark.parametrize(
        "filename",
        [
            "报告.txt",
            "café-文件.bin",
            "日本語ファイル.dat",
            "résumé-\U0001f4c4.pdf",
        ],
    )
    def test_content_length_counts_utf8_bytes_not_characters(
        self, monkeypatch: pytest.MonkeyPatch, filename: str
    ):
        payload = b"0123456789"
        monkeypatch.setattr(
            urllib3.filepost, "choose_boundary", lambda: PINNED_BOUNDARY
        )

        prepared = requests.Request(
            "POST", URL, files={"f": (filename, io.BytesIO(payload))}
        ).prepare()
        expected = [ParsedPart("f", filename, None, payload)]
        golden = render_expected_body(PINNED_BOUNDARY, expected)

        assert prepared.body == golden
        length = int(prepared.headers["Content-Length"])
        assert length == len(golden)
        # A character count would be smaller because the filename is multibyte.
        assert length > len(golden.decode("utf-8"))

    def test_repeated_names_keep_every_occurrence_and_input_position(self):
        data = [
            ("dup", "first"),
            ("plain", "p"),
            ("dup", "second"),
        ]
        files = [
            ("dup", ("a.txt", io.BytesIO(b"file-a"))),
            ("other", ("b.txt", io.BytesIO(b"file-b"))),
            ("dup", ("c.txt", io.BytesIO(b"file-c"))),
        ]

        prepared = requests.Request("POST", URL, data=data, files=files).prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert [(part.name, part.filename, part.payload) for part in parts] == [
            ("dup", None, b"first"),
            ("plain", None, b"p"),
            ("dup", None, b"second"),
            ("dup", "a.txt", b"file-a"),
            ("other", "b.txt", b"file-b"),
            ("dup", "c.txt", b"file-c"),
        ]
        # Four parts carry the repeated field name (two data + two file).
        assert prepared.body.count(b'name="dup"') == 4

    def test_dict_input_keeps_insertion_order(self):
        data = {"zebra": "z", "alpha": "a", "middle": "m"}
        files = {
            "zeta-file": ("z.txt", io.BytesIO(b"Z")),
            "alpha-file": ("a.txt", io.BytesIO(b"A")),
        }

        prepared = requests.Request("POST", URL, data=data, files=files).prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert [part.name for part in parts] == [
            "zebra",
            "alpha",
            "middle",
            "zeta-file",
            "alpha-file",
        ]

    def test_none_field_values_are_omitted_without_disturbing_order(self):
        data = [("a", "1"), ("a", None), ("a", "2"), ("b", None)]
        prepared = requests.Request(
            "POST", URL, data=data, files={"f": ("n.txt", b"z")}
        ).prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert [(part.name, part.payload) for part in parts] == [
            ("a", b"1"),
            ("a", b"2"),
            ("f", b"z"),
        ]
        assert prepared.headers["Content-Length"] == str(len(prepared.body))

    def test_bytes_field_names_and_values_are_preserved(self):
        prepared = requests.Request(
            "POST",
            URL,
            data=[
                (b"bytes-name", "中文值".encode()),
                ("str-name", b"raw-bytes"),
            ],
            files={"f": ("n.bin", io.BytesIO(b"\x00\x01"))},
        ).prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert [(part.name, part.payload) for part in parts] == [
            ("bytes-name", "中文值".encode()),
            ("str-name", b"raw-bytes"),
            ("f", b"\x00\x01"),
        ]

    def test_file_stream_is_not_consumed_by_request_construction_and_is_encoded_whole(
        self,
    ):
        stream = io.BytesIO(FILE_PAYLOAD_REPORT)
        request = requests.Request(
            "POST",
            URL,
            files=[("upload", (NON_ASCII_FILENAME, stream, "text/plain"))],
        )

        # Describing the transaction must not read the resource stream.
        assert stream.tell() == 0
        assert stream.getvalue() == FILE_PAYLOAD_REPORT

        prepared = request.prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert len(parts) == 1
        assert parts[0].filename == NON_ASCII_FILENAME
        assert parts[0].payload == FILE_PAYLOAD_REPORT
        assert prepared.headers["Content-Length"] == str(len(prepared.body))
        # Encoding buffers the stream into the body; the source is drained
        # by the single encode pass and now reports end-of-file.
        assert stream.tell() == len(FILE_PAYLOAD_REPORT)
        assert stream.read() == b""

    def test_partially_positioned_stream_is_read_from_its_current_position(self):
        stream = io.BytesIO(b"0123456789")
        stream.seek(4)

        prepared = requests.Request(
            "POST", URL, files={"f": ("tail.txt", stream)}
        ).prepare()
        parts = parse_multipart_body(prepared.body, prepared.headers["Content-Type"])

        assert parts[0].payload == b"456789"
        assert prepared.headers["Content-Length"] == str(len(prepared.body))

    def test_explicit_content_length_header_is_recomputed_for_multipart(self):
        prepared = requests.Request(
            "POST",
            URL,
            files={"f": ("a.txt", io.BytesIO(b"abc"))},
            headers={"Content-Length": "999"},
        ).prepare()

        assert prepared.headers["Content-Length"] == str(len(prepared.body))
        assert prepared.headers["Content-Length"] != "999"

    def test_content_length_is_recomputed_stably_after_auth_mutates_headers(self):
        def add_auth_header(
            prepared: requests.PreparedRequest,
        ) -> requests.PreparedRequest:
            prepared.headers["X-Test-Auth"] = "token-value"
            return prepared

        data, files, _streams, expected = canonical_scenario()
        # prepare_auth() runs after prepare_body() and recomputes the
        # Content-Length from the already-encoded body.
        prepared = requests.Request(
            "POST",
            URL,
            data=data,
            files=files,
            auth=add_auth_header,
        ).prepare()

        assert prepared.headers["X-Test-Auth"] == "token-value"
        assert prepared.headers["Content-Length"] == str(len(prepared.body))
        assert (
            parse_multipart_body(prepared.body, prepared.headers["Content-Type"])
            == expected
        )

    def test_string_data_with_files_is_a_value_error(self):
        with pytest.raises(ValueError, match="Data must not be a string"):
            requests.Request(
                "POST", URL, data="raw-string-body", files={"f": ("a.txt", b"x")}
            ).prepare()

    def test_failing_file_stream_propagates_resource_error(self):
        class BrokenStream(io.BytesIO):
            def read(self, size: int = -1) -> bytes:  # type: ignore[override]
                raise OSError("simulated stream read failure")

        with pytest.raises(OSError, match="simulated stream read failure"):
            requests.Request(
                "POST",
                URL,
                files={"f": ("a.txt", BrokenStream(b"payload"))},
            ).prepare()

    def test_prepared_copy_preserves_multipart_body_and_length(self):
        prepared, expected = prepare_canonical()
        copied = prepared.copy()

        assert copied.body == prepared.body
        assert copied.headers["Content-Length"] == prepared.headers["Content-Length"]
        assert (
            parse_multipart_body(copied.body, copied.headers["Content-Type"])
            == expected
        )


class TestMultipartTransactionOverSocket:
    """Full transaction lifecycle checks against a loopback raw socket."""

    def test_prepared_multipart_body_arrives_with_matching_length_and_order(self):
        data, files, _streams, expected = canonical_scenario()
        close_server = threading.Event()
        server = Server(echo_raw_request_handler, wait_to_close_event=close_server)

        with server as (host, port):
            session = requests.Session()
            request = requests.Request(
                "POST", f"http://{host}:{port}/upload", data=data, files=files
            )
            prepared = session.prepare_request(request)
            response = session.send(prepared, timeout=10)
            close_server.set()

        assert response.status_code == 200
        # The echo response body is the exact raw request bytes the server read.
        raw_request = response.content
        request_head, _, wire_body = raw_request.partition(b"\r\n\r\n")

        wire_content_length = int(
            re.search(rb"(?i)^content-length:\s*(\d+)", request_head, re.M).group(1)
        )
        wire_content_type = (
            re.search(rb"(?i)^content-type:\s*(.+)$", request_head, re.M)
            .group(1)
            .decode("utf-8")
            .strip()
        )

        assert wire_content_length == len(prepared.body)
        assert wire_content_length == len(wire_body)
        assert wire_body == prepared.body
        assert wire_content_type == prepared.headers["Content-Type"]
        assert parse_multipart_body(wire_body, wire_content_type) == expected

    def test_multipart_body_is_unchanged_across_307_redirect_lifecycle(self):
        data, files, _streams, expected = canonical_scenario()
        received_requests: list[bytes] = []

        def redirect_echo_handler(sock) -> bytes:
            first_request = read_full_http_request(sock)
            received_requests.append(first_request)
            sock.sendall(
                b"HTTP/1.1 307 Temporary Redirect\r\n"
                b"Content-Length: 0\r\n"
                b"Location: /target\r\n\r\n"
            )
            second_request = read_full_http_request(sock)
            received_requests.append(second_request)
            sock.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Length: "
                + str(len(second_request)).encode("ascii")
                + b"\r\n\r\n"
                + second_request
            )
            return second_request

        close_server = threading.Event()
        server = Server(redirect_echo_handler, wait_to_close_event=close_server)

        with server as (host, port):
            response = requests.post(
                f"http://{host}:{port}/start",
                data=data,
                files=files,
                allow_redirects=True,
                timeout=10,
            )
            close_server.set()

        assert response.status_code == 200
        assert len(response.history) == 1
        assert response.history[0].status_code == 307
        assert len(received_requests) == 2

        first_head, _, first_body = received_requests[0].partition(b"\r\n\r\n")
        second_head, _, second_body = received_requests[1].partition(b"\r\n\r\n")

        for head, body in ((first_head, first_body), (second_head, second_body)):
            content_length = int(
                re.search(rb"(?i)^content-length:\s*(\d+)", head, re.M).group(1)
            )
            assert content_length == len(body)

        # The redirect reuses the buffered encoded body (PreparedRequest.copy);
        # boundary, length and iteration order stay identical.
        assert second_body == first_body
        content_type = (
            re.search(rb"(?i)^content-type:\s*(.+)$", second_head, re.M)
            .group(1)
            .decode("utf-8")
            .strip()
        )
        assert parse_multipart_body(second_body, content_type) == expected
