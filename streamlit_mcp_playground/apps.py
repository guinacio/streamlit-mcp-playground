"""The page of an MCP App, as a server sends it (SEP-1865). Nothing in it is trusted.

`bridge.py` talks to the app, `sandbox.py` is the place where it runs. See docs/v3/plan.md, section 7.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from mcp import types as mcp

from .sandbox import domains, policy
from .security import Refused
from .types import AppSource, Domains, ServerView

NAME = "io.modelcontextprotocol/ui"
MIME = "text/html;profile=mcp-app"
SETTINGS = {"mimeTypes": [MIME]}  # what the client says to a server
VERSION = "2026-01-26"
HIGHEST = 720  # pixels, as in assets/app.js
MAX_HTML = 4 * 1024 * 1024
PERMISSIONS = ("camera", "microphone", "geolocation", "clipboardWrite")


@dataclass(frozen=True)
class AppPage:
    """The HTML of an app, and what the server asks for it."""

    html: str = field(repr=False)
    wants: Domains
    facts: dict[str, Any]


def page(result: mcp.ReadResourceResult, source: AppSource, server: ServerView | None) -> AppPage:
    """Check what the server sent for the address of the app."""
    item = next((c for c in result.contents if _mime(c.mime_type) == MIME), None)
    if item is None:
        raise Refused(f"The server did not send an app. It must have the type {MIME}.")
    raw = item.text.encode() if isinstance(item, mcp.TextResourceContents) else _decoded(item.blob)
    if len(raw) > MAX_HTML:
        raise Refused(f"The app is too large: {len(raw):,} bytes. The limit is {MAX_HTML:,}.")
    try:
        html = raw.decode()
    except UnicodeDecodeError as error:
        raise Refused("The app is not text in UTF-8.") from error
    # The content says what it needs. Without that, the list of resources can say it.
    listed = next((r.ui for r in server.resources if r.uri == source.uri), None) if server else None
    meta = _dict((item.meta or {}).get("ui")) or _dict(listed)
    csp = _dict(meta.get("csp"))
    wants = Domains(domains(csp.get("connectDomains")), domains(csp.get("resourceDomains")))
    facts: dict[str, Any] = {"resourceUri": source.uri, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    facts |= {"asks to connect to": list(wants.connect), "asks to load from": list(wants.resource)}
    # Never given. The names that a server made up are left out.
    never = [name for name in PERMISSIONS if name in _dict(meta.get("permissions"))]
    never += [name for name in ("frameDomains", "baseUriDomains") if csp.get(name)]
    if never:
        facts["asks for, but never gets"] = never
    return AppPage(html, wants, facts)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _mime(value: str | None) -> str:
    return re.sub(r"[\s\"]", "", value or "").lower()


def _decoded(blob: str) -> bytes:
    try:
        return base64.b64decode(blob, validate=False)
    except (binascii.Error, ValueError) as error:
        raise Refused("The app could not be decoded.") from error


def with_policy(html: str, allowed: Domains) -> str:
    """The HTML with its Content-Security-Policy in front, for a browser that does not take over the one of the proxy.

    It comes after the doctype, because without one the browser draws the page by old rules.
    """
    found = re.match(r"\s*<!doctype[^>]*>", html, re.IGNORECASE)
    start, rest = (found[0], html[found.end() :]) if found else ("<!doctype html>", html)
    return f'{start}<meta http-equiv="Content-Security-Policy" content="{policy(allowed)}">{rest}'
