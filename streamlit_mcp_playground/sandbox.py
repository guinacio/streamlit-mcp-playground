"""The place where an MCP App runs: a second origin with one fixed page, and the rules for what the app may load.

An app is HTML and JavaScript from a server. It never runs in the page of this app (origin A). The page holds a frame
with the proxy, `assets/proxy.html`, from another origin (B). The proxy holds a second frame with the app, which has no
origin at all. B is a small web server of its own in this process. It has that one page and nothing else: no session,
no cookie, no API. See docs/v3/plan.md, section 7.
"""

from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import re
import secrets
import socket
import threading
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import uvicorn

from .security import Rules
from .types import Domains

log = logging.getLogger(__name__)
ORIGIN = "MCP_PLAYGROUND_APPS_ORIGIN"
PORT = "MCP_PLAYGROUND_APPS_PORT"
DEFAULT_PORT = 8502
MAX_DOMAINS = 20
PROXY = Path(__file__).parent / "assets" / "proxy.html"
_ORIGIN = re.compile(r"https?://(?:[a-z0-9-]+\.)*[a-z0-9-]+(?::\d{1,5})?")
# A name with a dot and letters at the end. So no address in numbers, and no name of this computer or a local network.
_DOMAIN = re.compile(
    r"(?:https|wss)://(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9](?::\d{1,5})?"
)
_LOCAL = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


# What an app may load -----------------------------------------------------------------------------------------


def domains(values: Any) -> tuple[str, ...]:
    """The usable entries of a list that a server sent. The rest is dropped, so a server cannot write CSP text."""
    found = (
        [v.lower().rstrip("/") for v in values[:200] if isinstance(v, str) and len(v) < 300] if _is_list(values) else []
    )
    return tuple(dict.fromkeys(v for v in found if _is_domain(v)))[:MAX_DOMAINS]


def _is_list(value: Any) -> bool:
    return isinstance(value, list | tuple)


def _is_domain(value: str) -> bool:
    return bool(_DOMAIN.fullmatch(value)) and not (urlsplit(value).hostname or "").endswith(_LOCAL)


def policy(allowed: Domains) -> str:
    """The Content-Security-Policy of an app. It starts from the strict default of the specification.

    It has no 'self', because an app has no origin.
    """
    resource = "".join(f" {d}" for d in allowed.resource)
    font, connect = resource or " 'none'", " ".join(allowed.connect) or "'none'"
    return (
        f"default-src 'none'; script-src 'unsafe-inline'{resource}; style-src 'unsafe-inline'{resource}; "
        f"img-src data:{resource}; media-src data:{resource}; font-src{font}; connect-src {connect}; "
        "frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"
    )


def connections(allowed: Domains) -> str:
    """The header Connection-Allowlist (Chrome 152). A CSP does not stop WebRTC, DNS lookups, connections in advance,
    `rel=prerender` and speculation rules. This does. The proxy starts no app in a browser that does not know it."""
    addresses = (d.replace("wss://", "https://") for d in (*allowed.connect, *allowed.resource))  # it knows no wss
    names = " ".join(json.dumps(d) for d in dict.fromkeys(addresses))
    return f"({names});webrtc=block"


# The second origin --------------------------------------------------------------------------------------------


class Sandbox:
    """Origin B of this process, and the web server behind it.

    On your own computer B is the other loopback name: the page on `localhost`, the apps on `127.0.0.1`, or the other
    way round. Not only another port, because cookies ignore the port. A copy that others can reach has a second name
    only when the person who runs it sets one up.
    """

    def __init__(self, *, shared: bool, address: str | None = None, env: Mapping[str, str] = os.environ) -> None:
        self._key = secrets.token_bytes(32)
        self._sockets: list[socket.socket] = []
        self.port, self.fixed, self.problem = 0, env.get(ORIGIN, "").strip().lower().rstrip("/") or None, ""
        if self.fixed and not _ORIGIN.fullmatch(self.fixed):
            self.problem = f"{ORIGIN} is not an address like https://apps.example.com."
        elif shared and not self.fixed:
            self.problem = (
                f"Apps need a second address, and this copy has none. The person who runs it can set {ORIGIN}."
            )
        if self.problem:
            return
        try:
            if self.fixed:
                self.port = int(env.get(PORT, "") or DEFAULT_PORT)
                self._sockets = [_listen(address or "0.0.0.0", self.port)]  # noqa: S104  the address of the app itself
            else:
                self._sockets = _listen_local()
                self.port = self._sockets[0].getsockname()[1]
        except (OSError, ValueError, OverflowError) as error:
            self.problem = "The second address for apps could not be opened, see the log of the app."
            log.error("No MCP Apps. The port for %s could not be opened: %s", ORIGIN, error)
            return
        config = uvicorn.Config(
            self,
            interface="asgi3",
            lifespan="off",
            ws="none",
            log_config=None,
            access_log=False,
            server_header=False,
            limit_concurrency=200,
        )
        self._server = uvicorn.Server(config)
        run = {"target": self._server.run, "kwargs": {"sockets": self._sockets}}
        threading.Thread(name="mcp-apps", daemon=True, **run).start()

    def close(self) -> None:
        if self._sockets:
            self._server.should_exit = True

    def origin_for(self, host: str) -> str | None:
        """Origin B for a page that the browser opened at `host`, such as localhost:8501. None when there is none."""
        name = (urlsplit(f"//{host.lower()}").hostname or "") if host else ""
        if self.problem or not name:
            return None
        if self.fixed:
            return self.fixed if urlsplit(self.fixed).hostname != name else None
        other = {"localhost": "127.0.0.1", "127.0.0.1": "localhost"}.get(name)
        return other and f"http://{other}:{self.port}"

    def why_not(self, host: str) -> str:
        """Why there is no place for apps on this page. Empty when there is one."""
        if self.problem or self.origin_for(host):
            return self.problem
        if self.fixed:
            return "The page and the apps have the same host name. They need two different ones."
        return "Apps need a second address. Open this app as http://localhost to use them."

    def url(self, page: str, allowed: Domains) -> str | None:
        """The address of the proxy for a page with the origin `page`. The browser cannot change what is in it."""
        if not _ORIGIN.fullmatch(page) or not (origin := self.origin_for(urlsplit(page).netloc)):
            return None
        query = urlencode({"app": page, "connect": " ".join(allowed.connect), "resource": " ".join(allowed.resource)})
        return f"{origin}/?{query}&key={self._sign(query)}"

    def _sign(self, query: str) -> str:
        return hmac.digest(self._key, query.encode(), "sha256").hex()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """The web server of origin B. It answers one address with one page, and everything else with 404."""
        query, _, key = scope.get("query_string", b"").decode("latin-1").rpartition("&key=")
        good = scope["type"] == "http" and scope["method"] == "GET" and scope["path"] == "/"
        if not good or not hmac.compare_digest(key.encode(), self._sign(query).encode()):
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-length", b"0")]})
            return await send({"type": "http.response.body", "body": b""})
        values = {name: found[0] for name, found in parse_qs(query).items()}
        allowed = Domains(tuple(values.get("connect", "").split()), tuple(values.get("resource", "").split()))
        rules = f"{policy(allowed)}; frame-ancestors {values['app']}"
        headers = {
            "content-type": "text/html; charset=utf-8",
            "content-security-policy": rules,
            "connection-allowlist": connections(allowed),
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
            "x-dns-prefetch-control": "off",
        }
        raw = [(name.encode(), value.encode()) for name, value in headers.items()]
        await send({"type": "http.response.start", "status": 200, "headers": raw})
        return await send({"type": "http.response.body", "body": PROXY.read_bytes()})


@lru_cache
def current() -> Sandbox:
    """The one of this process, for the address that Streamlit listens on."""
    from streamlit import config

    address = config.get_option("server.address")
    return Sandbox(shared=Rules.read(address, config.get_option("server.allowedHosts") or []).shared, address=address)


def _listen(address: str, port: int) -> socket.socket:
    address = "127.0.0.1" if address == "localhost" else address.strip("[]")
    return socket.create_server((address, port), family=socket.AF_INET6 if ":" in address else socket.AF_INET)


def _listen_local() -> list[socket.socket]:
    """One free port on both loopback addresses. `localhost` can mean either, and no other program may answer there."""
    if not socket.has_ipv6:
        return [_listen("127.0.0.1", 0)]
    for _ in range(20):
        first = _listen("127.0.0.1", 0)
        try:
            return [first, _listen("::1", first.getsockname()[1])]
        except OSError as error:
            if error.errno != errno.EADDRINUSE:  # no IPv6 on this computer
                return [first]
            first.close()
    raise OSError("no free port")
