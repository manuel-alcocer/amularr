"""Client for a real qBittorrent sitting behind amularr's emulation."""

from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .web import Response

log = logging.getLogger(__name__)


class UpstreamError(Exception):
    pass


class Upstream:
    def __init__(self, url: str, username: str | None = None, password: str | None = None, timeout: float = 30.0):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self._cookie: str | None = None
        self._lock = threading.Lock()

    def _login(self) -> None:
        data = urlencode({"username": self.username or "", "password": self.password or ""}).encode()
        request = urllib.request.Request(f"{self.url}/api/v2/auth/login", data=data, headers={"Referer": self.url})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                cookie = response.headers.get("Set-Cookie", "").split(";", 1)[0]
                body = response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise UpstreamError(f"cannot sign in to {self.url}: {exc}") from exc
        if not cookie or b"Fails" in body:
            raise UpstreamError(f"{self.url} rejected the username or password")
        self._cookie = cookie

    def request(
        self,
        method: str,
        route: str,
        params: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Response:
        """Send one Web API call. ``params`` go in the query for GET and as a
        form for POST, unless a raw ``body`` is given."""
        for attempt in (0, 1):
            with self._lock:
                if self.username and self._cookie is None:
                    self._login()
                cookie = self._cookie
            url = f"{self.url}/api/v2/{route}"
            data = None
            headers = {"Referer": self.url}
            if body is not None:
                # Raw body (a multipart .torrent upload): params stay in the query.
                data = body
                if content_type:
                    headers["Content-Type"] = content_type
                if params:
                    url += "?" + urlencode(params)
            elif method == "POST":
                data = urlencode(params or {}).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            elif params:
                url += "?" + urlencode(params)
            if cookie:
                headers["Cookie"] = cookie
            request = urllib.request.Request(url, data=data, headers=headers, method=method if method != "HEAD" else "GET")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return Response(response.status, response.read(), response.headers.get("Content-Type", "text/plain"))
            except urllib.error.HTTPError as exc:
                if exc.code == 403 and self.username and attempt == 0:
                    with self._lock:
                        self._cookie = None
                    continue
                return Response(exc.code, exc.read(), exc.headers.get("Content-Type", "text/plain"))
            except (urllib.error.URLError, OSError) as exc:
                raise UpstreamError(f"{self.url} unreachable: {exc}") from exc
        raise UpstreamError("unreachable")  # pragma: no cover - loop always returns
