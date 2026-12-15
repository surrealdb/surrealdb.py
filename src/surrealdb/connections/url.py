from enum import Enum
from urllib.parse import ParseResult, urlparse

from surrealdb.errors import InvalidUrlError, UnsupportedEngineError


class UrlScheme(Enum):
    HTTP = "http"
    HTTPS = "https"
    WS = "ws"
    WSS = "wss"
    MEM = "mem"
    FILE = "file"
    MEMORY = "memory"
    SURREALKV = "surrealkv"
    SURREALKV_VERSIONED = "surrealkv+versioned"


# Embedded forms that are documented without a `://` separator. `urlparse`
# reports an empty scheme for these, so they are matched against the whole
# string instead. Kept to the documented spellings rather than falling back to
# the raw URL for any scheme-less input, which would quietly accept nonsense
# like `Surreal("http")` as an HTTP connection to nowhere.
_BARE_SCHEMES = {"memory"}


class Url:
    def __init__(self, url: str) -> None:
        # `urlparse` raises for an unterminated IPv6 literal, and `.hostname` /
        # `.port` raise for a malformed or out-of-range port. Those are bare
        # `ValueError`s, so `except SurrealError` did not cover them even though
        # an unrecognised *scheme* was already mapped into the hierarchy - the
        # same call failed inside or outside the hierarchy depending on which
        # part of the URL was wrong.
        try:
            parsed_url = urlparse(url)
        except ValueError as error:
            raise InvalidUrlError(f"Could not parse URL {url!r}: {error}") from error

        # Every remote transport appends `/rpc` to this, so a trailing slash or
        # `/rpc` on the endpoint doubles up: `http://host/` became
        # `http://host//rpc`, which surfaced in connection error messages. Only
        # the path's last segment is taken off - removing every "/rpc" in the
        # string took the host from `ws://rpc.example.com` and the proxy path
        # from `https://h/rpcproxy/rpc` - and only when there is a netloc, so
        # `mem://` does not collapse to `mem:`.
        if parsed_url.netloc:
            path = parsed_url.path.rstrip("/")
            if path.endswith("/rpc"):
                path = path[: -len("/rpc")]
            self._parsed: ParseResult | None = parsed_url._replace(path=path)
            self.raw_url = self._parsed.geturl()
        else:
            self._parsed = None
            self.raw_url = url

        scheme = url if url in _BARE_SCHEMES else parsed_url.scheme
        try:
            self.scheme = UrlScheme(scheme)
        except ValueError as error:
            # `UrlScheme(...)` raises a bare `ValueError` for anything it does
            # not recognise, which escaped the `SurrealError` hierarchy and so
            # was not caught by `except SurrealError`.
            raise UnsupportedEngineError(url) from error

        try:
            self.hostname = parsed_url.hostname
            self.port = parsed_url.port
        except ValueError as error:
            raise InvalidUrlError(f"Could not parse URL {url!r}: {error}") from error

    def join(self, endpoint: str) -> str:
        """The URL of *endpoint*, such as ``/rpc``, under this URL's path.

        The query string and fragment stay at the end, where they belong.
        """
        endpoint = "/" + endpoint.lstrip("/")
        if self._parsed is None:
            return f"{self.raw_url}{endpoint}"
        return self._parsed._replace(path=f"{self._parsed.path}{endpoint}").geturl()
