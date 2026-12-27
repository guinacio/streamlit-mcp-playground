"""What the page shows around an MCP App. The app itself is in a frame, see `sandbox.py`. All text here is only text."""

from __future__ import annotations

from .render import STATUS, clip, tile, whole
from .security import visible
from .types import AppStep, AppView, Ask, ServerView, ToolCall
from .ui.view import Node, button, h, icon


def offer(call: ToolCall, why_not: str, opened: bool = False) -> Node | None:
    """The button that starts the app of a call, or the reason why there is none."""
    if call.app is None or call.caller == "app" or call.status not in {"done", "error"} or opened:
        return None
    if why_not:
        return h("p", {"class": "quiet"}, f"This tool has an app. {why_not}")
    return button("btn soft", ["app", call.id], icon("play"), "Show the app")


def offers(calls: list[ToolCall], why_not: str) -> Node | None:
    """Below the steps of a turn in the chat."""
    if not calls:
        return None
    if why_not:
        return h("p", {"class": "quiet told"}, f"{_names(calls)} an app. {why_not}")
    rows = (
        h("p", {"class": "told"}, h("code", {}, _name(call.tool)), "has an app from the server.", offer(call, ""))
        for call in calls
    )
    return h("div", {}, tuple(rows))


def _name(tool: str) -> str:
    """Hidden characters in it could turn the words of this app around."""
    return visible(clip(tool, 80), lines=False)


def _names(calls: list[ToolCall]) -> str:
    names = list(dict.fromkeys(_name(call.tool) for call in calls))
    return f"{', '.join(names)} {'has' if len(names) == 1 else 'have'}"


def head(app: AppView, view: ServerView | None) -> Node:
    ended = app.status == "ended"
    note = None
    if ended:
        note = h("p", {"class": "notice"}, icon("destroy"), app.why)
    elif app.status == "loading":
        note = h("p", {"class": "quiet"}, "Reading the app")
    return h(
        "div",
        {},
        h(
            "header",
            {"class": "app-head", "focus": app.id},
            tile(view),
            h(
                "div",
                {},
                h("h2", {}, h("code", {}, _name(app.call.tool))),
                h("p", {}, f"From the server {app.call.server}. Not part of this app. Do not type a password here."),
            ),
            button("btn", ["app", app.call.id], "Start again") if ended else None,
            button("btn", ["app_close", app.id], "Close", disabled=app.status == "closing"),
        ),
        _domains(app) if app.status == "open" else None,
        note,
    )


def _domains(app: AppView) -> Node | None:
    if not app.wants:
        return None
    names = ", ".join(dict.fromkeys((*app.wants.connect, *app.wants.resource)))
    if app.allowed:
        return h("p", {"class": "asks"}, h("span", {}, "You allowed it to use ", h("code", {}, names)))
    about = " It can send there what it knows. It starts again when you allow this."
    return h(
        "p",
        {"class": "asks"},
        h("span", {}, "It asks to use ", h("code", {}, names), about),
        button("btn", ["app_allow", app.id], "Allow"),
    )


def steps(app: AppView) -> Node | None:
    """What the app did, newest first."""
    if not app.steps:
        return None
    more = h("p", {"class": "quiet"}, f"{app.more} earlier ones are not shown") if app.more else None
    return h("div", {"class": "app-steps"}, h("h3", {}, "What it asked for"), tuple(map(_step, app.steps[::-1])), more)


def _step(step: AppStep) -> Node:
    call = step.call
    if call is None:
        return h("p", {"class": "line"}, clip(step.text, 600))
    return h(
        "div",
        {"class": f"line {call.status}"},
        button("link", ["call", call.id], _name(call.tool)),
        h("span", {}, STATUS[call.status]),
        button("link", ["cancel", call.id], "Stop") if call.status == "running" else None,
    )


def message(ask: Ask, view: ServerView | None) -> Node:
    """The app wants to say something to the model. The person decides, and sends it."""
    about = f"The app of the server {ask.server} wrote this for the model. You can change it before you send it."
    return h(
        "section",
        {"class": "decide", "focus": ask.id},
        h("header", {}, tile(view), h("div", {}, h("h3", {}, "Put a message in the message box?"), h("p", {}, about))),
        whole({"message": ask.message}),
        h(
            "footer",
            {},
            button("btn primary", ["answer", ask.id, "accept"], "Put it in the box"),
            button("btn", ["answer", ask.id, "decline"], "Decline"),
        ),
    )
