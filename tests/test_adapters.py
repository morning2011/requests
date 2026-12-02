import pickle
from unittest import mock

import pytest
import urllib3.exceptions

import requests
import requests.adapters
from requests import exceptions as exc


def _prepared_request(url="http://example.com/path"):
    return requests.Request(method="GET", url=url).prepare()


def _adapter_with_failing_pool(error):
    """Return an adapter and an active patch whose pool raises ``error."""
    adapter = requests.adapters.HTTPAdapter()
    pool = mock.Mock()
    pool.urlopen.side_effect = error
    patcher = mock.patch.object(
        adapter, "get_connection_with_tls_context", return_value=pool
    )
    patcher.start()
    return adapter, pool, patcher


def test_request_url_handles_leading_path_separators():
    """See also https://github.com/psf/requests/issues/6643."""
    a = requests.adapters.HTTPAdapter()
    p = requests.Request(method="GET", url="http://127.0.0.1:10000//v:h").prepare()
    assert "//v:h" == a.request_url(p, {})


def test_connect_timeout_preserves_request_stage_and_cause():
    original = urllib3.exceptions.MaxRetryError(
        mock.Mock(),
        "http://example.com/path",
        reason=urllib3.exceptions.ConnectTimeoutError(None, "", "timed out"),
    )
    adapter, pool, patcher = _adapter_with_failing_pool(original)
    request = _prepared_request()

    try:
        with pytest.raises(exc.ConnectTimeout) as caught:
            adapter.send(request)
    finally:
        patcher.stop()

    error = caught.value
    assert error.request is request
    assert error.request.url == "http://example.com/path"
    assert error.stage == "connect"
    # The low-level exception is preserved as both the cause and an argument.
    assert error.__cause__ is original
    assert error.args[0] is original


def test_read_timeout_preserves_request_stage_and_cause():
    original = urllib3.exceptions.ReadTimeoutError(None, "", "read timed out")
    adapter, pool, patcher = _adapter_with_failing_pool(original)
    request = _prepared_request()

    try:
        with pytest.raises(exc.ReadTimeout) as caught:
            adapter.send(request)
    finally:
        patcher.stop()

    error = caught.value
    assert error.request is request
    assert error.stage == "read"
    assert error.__cause__ is original
    assert error.args[0] is original


def test_proxy_error_preserves_request_stage_proxy_and_cause():
    proxy = "http://user:secretpass@proxy.example:3128"
    original = urllib3.exceptions.MaxRetryError(
        mock.Mock(),
        "http://example.com/path",
        reason=urllib3.exceptions.ProxyError(
            "Unable to connect to proxy",
            urllib3.exceptions.NewConnectionError(None, "connection refused"),
        ),
    )
    adapter, pool, patcher = _adapter_with_failing_pool(original)
    request = _prepared_request()

    try:
        with pytest.raises(exc.ProxyError) as caught:
            adapter.send(request, proxies={"http": proxy})
    finally:
        patcher.stop()

    error = caught.value
    assert error.request is request
    assert error.stage == "proxy"
    assert error.__cause__ is original
    assert error.args[0] is original
    # The proxy is recorded without its embedded credentials.
    assert error.proxy == "http://proxy.example:3128"
    assert "secretpass" not in error.proxy


def test_proxy_credentials_are_scrubbed_from_error_text():
    proxy = "http://user:secretpass@proxy.example:3128"
    leaky_message = (
        "cannot reach http://user:secretpass@proxy.example:3128 "
        "or http%3A%2F%2Fuser%3Asecretpass%40proxy.example%3A3128"
    )
    original = urllib3.exceptions.MaxRetryError(
        mock.Mock(),
        "http://example.com/path",
        reason=urllib3.exceptions.ProxyError(
            leaky_message,
            urllib3.exceptions.NewConnectionError(None, leaky_message),
        ),
    )
    adapter, pool, patcher = _adapter_with_failing_pool(original)

    try:
        with pytest.raises(exc.ProxyError) as caught:
            adapter.send(_prepared_request(), proxies={"http": proxy})
    finally:
        patcher.stop()

    rendered = str(caught.value)
    assert "secretpass" not in rendered
    assert "user:secretpass" not in rendered
    assert "http://proxy.example:3128" in rendered
    # The recorded proxy attribute is sanitized as well.
    assert caught.value.proxy == "http://proxy.example:3128"


def test_connection_error_preserves_stage_and_cause_without_proxy():
    original = urllib3.exceptions.ProtocolError("connection reset")
    adapter, pool, patcher = _adapter_with_failing_pool(original)
    request = _prepared_request()

    try:
        with pytest.raises(exc.ConnectionError) as caught:
            adapter.send(request)
    finally:
        patcher.stop()

    error = caught.value
    assert error.request is request
    assert error.stage == "connection"
    assert error.proxy is None
    assert error.__cause__ is original
    assert error.args[0] is original


def test_generic_max_retry_error_falls_back_to_connection_error():
    original = urllib3.exceptions.MaxRetryError(
        mock.Mock(),
        "http://example.com/path",
        reason=urllib3.exceptions.NewConnectionError(None, "failed"),
    )
    adapter, pool, patcher = _adapter_with_failing_pool(original)

    try:
        with pytest.raises(exc.ConnectionError) as caught:
            adapter.send(_prepared_request())
    finally:
        patcher.stop()

    assert caught.value.stage == "connection"
    assert caught.value.__cause__ is original


def test_unwrapped_proxy_error_keeps_request_and_stage():
    original = urllib3.exceptions.ProxyError(
        "proxy failure", urllib3.exceptions.HTTPError("boom")
    )
    adapter, pool, patcher = _adapter_with_failing_pool(original)

    try:
        with pytest.raises(exc.ProxyError) as caught:
            adapter.send(_prepared_request())
    finally:
        patcher.stop()

    assert caught.value.stage == "proxy"
    assert caught.value.request is not None
    assert caught.value.__cause__ is original


def test_invalid_proxy_url_records_stage_and_sanitized_proxy():
    adapter = requests.adapters.HTTPAdapter()
    request = _prepared_request("http://example.com")

    with pytest.raises(exc.InvalidProxyURL) as caught:
        adapter.send(request, proxies={"http": "http:/badproxyurl:3128"})

    assert caught.value.request is request
    assert caught.value.stage == "proxy"
    assert "badproxyurl" in caught.value.proxy


def test_request_exception_is_pickleable_with_context():
    request = _prepared_request()
    # Use a plain built-in exception so the whole chain is picklable; the
    # requests-level wrapper is what carries the new context.
    error = exc.ProxyError(
        OSError("proxy connection refused"),
        request=request,
        stage="proxy",
        proxy="http://user:secretpass@proxy.example:3128",
    )

    restored = pickle.loads(pickle.dumps(error))

    assert isinstance(restored, exc.ProxyError)
    assert restored.stage == "proxy"
    assert restored.proxy == "http://proxy.example:3128"
    assert restored.request.url == "http://example.com/path"
    assert "secretpass" not in str(restored)


def test_exception_kwargs_remain_backwards_compatible():
    # Constructing exceptions the historical way must keep working and leave
    # the new attributes unset rather than raising.
    error = exc.ConnectionError("plain message")
    assert error.stage is None
    assert error.proxy is None
    assert error.request is None
    assert str(error) == "plain message"
