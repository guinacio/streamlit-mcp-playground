"""The open MCP Apps on a page: the frame of each one, and the questions that they cause."""

from __future__ import annotations

from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import streamlit as st

from .. import render_apps, sandbox
from ..bridge import MAX_OPEN
from ..types import AppView, Ask
from .session import state, view, workspace
from .view import ASSETS


def origin() -> str:
    """The address of this page, as the browser sent it with its WebSocket. `web.py` has checked it."""
    return st.context.headers.get("Origin") or ""


def why_not() -> str:
    """Why no app can start on this page. Empty when one can."""
    return sandbox.current().why_not(urlsplit(origin()).netloc)


def questions() -> None:
    """In a place of their own, that no frame is in. So a click that was meant for an app does not answer one."""
    from . import parts

    with st.container(key="app-asks"):
        if ask := next(filter(of_app, workspace().asks()), None):  # one, so that none moves into the place of another
            parts.question(ask)


def of_app(ask: Ask) -> bool:
    """Whether an app is behind this question. A server can also ask while a call of an app runs."""
    if ask.app:
        return True
    if ask.call_id is None:  # on an older connection nobody knows the cause. It can be an app that reads a resource.
        return ask.kind in {"form", "url"} and any(a.call.server == ask.server for a in workspace().apps.views())
    call = workspace().call(ask.call_id)
    return call is not None and call.caller == "app"


def frames() -> None:
    """The apps of this page. Each has its own place, also an empty one: a frame that moves would start again."""
    views = {app.slot: app for app in workspace().apps.views()}
    for slot in range(MAX_OPEN):
        with st.container(key=f"app-{slot}"):
            if app := views.get(slot):
                _one(app)


def _one(app: AppView) -> None:
    view(render_apps.head(app, workspace().server(app.call.server)), f"app-head-{app.id}")
    if app.status in {"open", "closing"}:
        _frame(app)
    view(render_apps.steps(app), f"app-steps-{app.id}")


@lru_cache
def _script() -> str:
    return (ASSETS / "app.js").read_text(encoding="utf-8")


def _frame(app: AppView) -> None:
    apps, name = workspace().apps, f"frame-{app.id}"

    def reported() -> None:
        """Before the page is drawn, so that the answers go out with it."""
        apps.take(app.id, _box(state.get(name)))

    data = {
        "url": sandbox.current().url(origin(), app.allowed),
        "title": f"App from the server {app.call.server}",
        "mount": app.mount,
        "seen": app.seen,
        "messages": [list(item) for item in app.messages],
        "inert": any(of_app(ask) or ask.server == app.call.server for ask in workspace().asks()),
        "hold": bool(state.adding or state.setup),
    }
    component = st.components.v2.component("mcp_app", js=_script(), isolate_styles=False)
    found = component(data=data, key=name, on_box_change=reported)
    apps.take(app.id, _box(found))  # Streamlit can lose the call above when another click stops a run


def _box(found: Any) -> Any:
    return getattr(found, "box", None)
