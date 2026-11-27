"""The one place that touches the network: a single bounded, polite GET/POST."""
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from http.client import HTTPException

import georgia_data

TIMEOUT_S = 15
MAX_BYTES = 2_000_000

# Every URL in this package is a constant. This list is the second lock: a
# redirect, a typo or a future edit cannot send a request anywhere else.
ALLOWED_HOSTS = frozenset({
    "nbg.gov.ge",
    "api-core.kursi.ge",
    "static.bb.ge",
    "currency.crystal.ge",
    "fxrates.mbc.com.ge",
    "sgp.ge",
    "api.wissol.ge",
    "air.gov.ge",
    "api.met.no",
    "pc-axis.geostat.ge",
})

Response = namedtuple("Response", "status headers body")


class FetchError(Exception):
    """kind is one of: blocked, timeout, network, http, too_large, parse, refused."""

    def __init__(self, kind, reason):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


def user_agent(contact=None):
    """Every upstream sees `georgia-data/<version>`. Only MET Norway also gets a contact (it requires one)."""
    base = f"georgia-data/{georgia_data.__version__}"
    return f"{base} {contact}" if contact else base


def _check_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise FetchError("refused", "url not on the allowlist")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _transport(req, timeout, max_bytes):
    """The real network call. Tests replace this one function."""
    opener = urllib.request.build_opener(_SafeRedirect())
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read(max_bytes + 1)
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, headers, body


def fetch(url, *, data=None, headers=None, timeout=TIMEOUT_S, max_bytes=MAX_BYTES, contact=None, allow_304=False):
    """GET (or POST when `data` bytes are given). Raises FetchError, never returns a non-2xx.
    `allow_304` is for a caller that sent If-Modified-Since: a 304 then comes back as an empty Response."""
    _check_url(url)
    hdrs = {"User-Agent": user_agent(contact), "Accept": "application/json, */*;q=0.5"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        status, resp_headers, body = _transport(req, timeout, max_bytes)
    except urllib.error.HTTPError as e:
        if allow_304 and e.code == 304:
            return Response(304, {k.lower(): v for k, v in (e.headers.items() if e.headers else ())}, b"")
        if e.code in (401, 403, 429, 451):
            raise FetchError("blocked", f"blocked (HTTP {e.code})") from None
        raise FetchError("http", f"HTTP {e.code}") from None
    except (socket.timeout, TimeoutError):
        raise FetchError("timeout", f"timeout after {timeout}s") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise FetchError("timeout", f"timeout after {timeout}s") from None
        raise FetchError("network", "network error") from None
    except (ssl.SSLError, ConnectionError, OSError, HTTPException):
        raise FetchError("network", "network error") from None
    except (UnicodeError, ValueError):   # a header http.client refuses to encode (S1527 review F1)
        raise FetchError("request", "request refused before sending") from None
    if len(body) > max_bytes:
        raise FetchError("too_large", "response too large")
    if not (200 <= status < 300 or (allow_304 and status == 304)):
        raise FetchError("http", f"HTTP {status}")
    return Response(status, resp_headers, body)


def fetch_json(url, **kw):
    """fetch + decode."""
    return decode_json(fetch(url, **kw))


def decode_json(resp):
    """utf-8-sig because Geostat prefixes a BOM."""
    try:
        return json.loads(resp.body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FetchError("parse", "parse failed") from None
