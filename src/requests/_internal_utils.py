"""
requests._internal_utils
~~~~~~~~~~~~~~

Provides utility functions that are consumed internally by Requests
which depend on extremely few external helpers (such as compat)
"""

import re
from typing import Any

from .compat import builtin_str, quote, urlparse, urlunparse

_VALID_HEADER_NAME_RE_BYTE = re.compile(rb"^[^:\s][^:\r\n]*\Z")
_VALID_HEADER_NAME_RE_STR = re.compile(r"^[^:\s][^:\r\n]*\Z")
_VALID_HEADER_VALUE_RE_BYTE = re.compile(rb"^\S[^\r\n]*\Z|^\Z")
_VALID_HEADER_VALUE_RE_STR = re.compile(r"^\S[^\r\n]*\Z|^\Z")

_HEADER_VALIDATORS_STR = (_VALID_HEADER_NAME_RE_STR, _VALID_HEADER_VALUE_RE_STR)
_HEADER_VALIDATORS_BYTE = (_VALID_HEADER_NAME_RE_BYTE, _VALID_HEADER_VALUE_RE_BYTE)
HEADER_VALIDATORS = {
    bytes: _HEADER_VALIDATORS_BYTE,
    str: _HEADER_VALIDATORS_STR,
}


def to_native_string(string: str | bytes, encoding: str = "ascii") -> str:
    """Given a string object, regardless of type, returns a representation of
    that string in the native string type, encoding and decoding where
    necessary. This assumes ASCII unless told otherwise.
    """
    if isinstance(string, builtin_str):
        out = string
    else:
        out = string.decode(encoding)

    return out


def unicode_is_ascii(u_string: str) -> bool:
    """Determine if unicode string only contains ASCII characters.

    :param str u_string: unicode string to check. Must be unicode
        and not Python 2 `str`.
    :rtype: bool
    """
    assert isinstance(u_string, str)
    try:
        u_string.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def sanitize_proxy_url(proxy: str) -> str:
    """Return ``proxy`` with any embedded credentials and fragment removed.

    Proxy URLs commonly carry basic authentication information
    (``scheme://user:password@host:port``). They must never be reproduced
    verbatim in exception messages or log records, so this strips the
    ``userinfo`` component while preserving scheme, host, port and path.

    :param proxy: A proxy URL, possibly containing ``user:password@``.
    :rtype: str
    """
    parsed = urlparse(proxy)

    # Mirror :func:`requests.utils.urldefragauth` for scheme-less inputs such
    # as ``"user:password@host:3128"``.
    netloc = parsed.netloc
    path = parsed.path
    if not netloc:
        netloc, path = path, netloc

    netloc = netloc.rsplit("@", 1)[-1]

    return urlunparse((parsed.scheme, netloc, path, parsed.params, parsed.query, ""))


def sanitize_proxy_credentials(message: Any, proxy: str | None) -> Any:
    """Remove proxy credentials from an exception ``message``.

    Lower-level network libraries (urllib3, PySocks, the socket layer) may
    embed the fully qualified proxy URL -- including its password -- in their
    error text. This is a defence-in-depth sweep applied before the message is
    surfaced as a Requests exception, replacing both the raw and the
    percent-encoded forms of the authenticated proxy URL.

    Exception instances have their text representation scrubbed and are
    returned unchanged in type (the scrubbed text replaces their arguments);
    any other non-string, non-exception value is returned untouched.
    """
    if not proxy or isinstance(message, bool):
        return message

    if isinstance(message, BaseException):
        scrubbed_args = tuple(
            sanitize_proxy_credentials(arg, proxy) for arg in message.args
        )
        if scrubbed_args != message.args:
            message.args = scrubbed_args
        return message

    if not isinstance(message, str):
        return message

    sanitized = sanitize_proxy_url(proxy)
    if sanitized == proxy:
        # The proxy carried no userinfo, so there is nothing to scrub.
        return message

    cleaned = message.replace(proxy, sanitized)
    encoded_proxy = quote(proxy, safe="")
    if encoded_proxy != proxy:
        cleaned = cleaned.replace(encoded_proxy, quote(sanitized, safe=""))
    return cleaned
