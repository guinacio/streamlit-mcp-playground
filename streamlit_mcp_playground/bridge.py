"""The MCP Apps that are open in one session, and what they may ask for. Python decides here, on the background loop.

Every message of an app is from the server that the app came from, or worse. It passes the proxy and `assets/app.js`,
which only count it. A message that is not in the list below is refused. See docs/v3/plan.md, section 7.2.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mcp import types as mcp

from . import apps
from .asks import Asks
from .connections import Connection, explain
from .security import Refused, check_url, kind_of, visible
from .types import AppSource, AppStep, AppView, Ask, Domains, ToolCall, ToolInfo

if TYPE_CHECKING:
    from .workspaces import Workspace

MAX_OPEN = 3  # apps in one session. Each has a fixed place on the page.
MAX_MESSAGE = 1_000_000  # characters from an app
MAX_ANSWER = 4_000_000  # characters of one result for an app
PER_MINUTE = {"messages": 600, "calls": 30, "reads": 60, "questions": 10}
MAX_REFUSED = 50  # messages of one app
MAX_WAITING = 8  # requests of one app
LOAD_LIMIT = START_LIMIT = 30.0  # seconds
READ_LIMIT = 60.0
GOODBYE = 2.0  # for the app to save its work, after the person closes it
STEPS = 50
LONG = 4000  # characters of a message to the model, or of a log line
STOPPED = {
    "flood": "It sent too many messages, or took the keyboard, so it was closed.",
    "browser": "This browser cannot keep an app from sending data out, so no app starts here. "
    "Try a current version of Chrome.",
}
# A few of the names from the specification, with the colors of this app.
STYLE = {
    "--color-background-primary": "light-dark(#ffffff, #1b2729)",
    "--color-background-secondary": "light-dark(#f1f5f4, #243235)",
    "--color-background-info": "light-dark(#dcefe8, #1d3d37)",
    "--color-text-primary": "light-dark(#14282a, #e4edeb)",
    "--color-text-secondary": "light-dark(#4d6365, #9fb1b0)",
    "--color-text-info": "light-dark(#0e6b57, #7fd6bd)",
    "--color-text-danger": "light-dark(#a8281f, #ffa69d)",
    "--color-border-primary": "light-dark(#e1e9e7, #2b3a3d)",
    "--font-sans": "system-ui, sans-serif",
    "--font-mono": "ui-monospace, monospace",
    "--border-radius-md": "8px",
}


class Answered(Refused):
    """The answer to a request is an error."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


class App:
    """One open app: the messages in both directions, and the requests that wait for an answer."""

    def __init__(self, app_id: str, slot: int, call: ToolCall, connection: Connection, home: Apps) -> None:
        self.id, self.slot, self.call, self.connection, self._home = app_id, slot, call, connection, home
        self.status, self.why = "loading", ""
        self.page: apps.AppPage | None = None
        self.allowed, self.theme = Domains(), "light"
        self._steps: deque[AppStep] = deque(maxlen=STEPS)
        self._count = 0
        self._numbers = itertools.count(1)
        self._out: list[tuple[int, dict[str, Any]]] = []
        self._mount: str | None = None
        self._old: set[str] = set()  # frames that are gone
        self._seen = 0
        self._greeted = self._ready = False  # after `ui/initialize`, and after `ui/notifications/initialized`
        self._work: dict[str, asyncio.Task[None]] = {}  # by the JSON of the ID of the request
        self._asks: set[str] = set()
        self._times: dict[str, deque[float]] = {name: deque() for name in PER_MINUTE}
        self._refusals = 0
        self._goodbye = asyncio.Event()
        self._timer: asyncio.TimerHandle | None = None

    @property
    def source(self) -> AppSource:
        assert self.call.app is not None  # noqa: S101  `Apps.show` checks it
        return self.call.app

    @property
    def busy(self) -> bool:
        return self.status in {"loading", "closing"} or bool(self._work)

    def view(self) -> AppView:
        calls = self._home.call
        steps = tuple(replace(s, call=calls(s.call.id) or s.call) if s.call else s for s in list(self._steps))
        return AppView(
            self.id,
            self.call,
            self.slot,
            self.status,
            self.why,
            self.page.wants if self.page else Domains(),
            self.allowed,
            steps,
            self._count - len(steps),
            self._mount,
            self._seen,
            tuple(self._out),
        )

    # Life -----------------------------------------------------------------------------------------------------

    async def load(self) -> None:
        """Read the page of the app. Only now, because the person clicked."""
        try:
            result = await self.connection.read_raw(self.source.uri, LOAD_LIMIT)
            self.page = apps.page(result, self.source, self.connection.view)
            if len(json.dumps(self.source.result)) > MAX_ANSWER:
                raise Refused("The result of the call is too large for an app.")
        except Exception as error:
            return self.end(f"The app could not be read. {self._home.clean(explain(error)[1])}")
        if self.status == "loading":
            self.status = "open"
            self._home.note(self.call.id, self.page.facts | {"allowed": []})
            self._start()
        return None

    async def allow(self) -> None:
        """The person lets the app load what it asked for. It starts again, with the new rules."""
        if self.status == "open" and self.page and await self.say_goodbye("It starts again."):
            self.status = "open"
            self.allowed = self.page.wants
            names = dict.fromkeys((*self.allowed.connect, *self.allowed.resource))
            self._home.note(self.call.id, self.page.facts | {"allowed": list(names)})
            self._start()

    def _start(self, mount: str | None = None) -> None:
        """Send the page to a new frame, and forget what an earlier frame was doing."""
        assert self.page  # noqa: S101
        if self._mount:
            self._old.add(self._mount)
        self._mount, self._seen, self._greeted, self._ready = mount, 0, False, False
        self._let_go()
        self._out.clear()
        html = apps.with_policy(self.page.html, self.allowed)
        self._send({"method": "ui/notifications/sandbox-resource-ready", "params": {"html": html}})
        self._later(START_LIMIT, lambda: self._ready or self.end("The app did not start."))

    def _later(self, wait: float, work: Callable[[], Any]) -> None:
        if self._timer:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(wait, work)

    def _let_go(self) -> None:
        """Nobody waits for the answers any more. A call that runs goes on, and ends in the list of calls."""
        self._home.asks.close(self._asks)
        self._work.clear()

    def end(self, why: str) -> None:
        if self.status != "ended":
            self.status, self.why = "ended", why
            self._out.clear()
            self._let_go()
            self._goodbye.set()
            if self._timer:
                self._timer.cancel()
            self._home.changed()

    async def say_goodbye(self, reason: str) -> bool:
        """The specification wants the host to tell an app before it goes, and to wait for a moment.

        False when the app has ended in another way, or somebody else already waits.
        """
        if self.status in {"closing", "ended"}:
            return False
        running, self.status = self.status == "open" and self._ready, "closing"
        self._let_go()
        if running:
            self._goodbye.clear()
            self._send({"id": "goodbye", "method": "ui/resource-teardown", "params": {"reason": reason}})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._goodbye.wait(), GOODBYE)
        return self.status == "closing"

    # Messages -------------------------------------------------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        self._out.append((next(self._numbers), {"jsonrpc": "2.0", **message}))
        self._home.changed()

    def set_theme(self, theme: str) -> None:
        if theme != self.theme:
            self.theme = theme
            if self._ready and self.status == "open":
                self._send({"method": "ui/notifications/host-context-changed", "params": {"theme": theme}})

    def take(self, box: Any) -> None:
        """What `assets/app.js` reports. It can come twice, late, or from a frame that is gone."""
        if self.status not in {"open", "closing"} or not isinstance(box, dict):
            return
        mount, got, sent = box.get("mount"), box.get("got"), box.get("out")
        if not isinstance(mount, str) or mount in self._old or not isinstance(got, int) or not isinstance(sent, list):
            return
        if self._mount is None:
            self._mount = mount
        elif mount != self._mount:  # Streamlit made the frame again, so the app has lost its state
            self._start(mount)
        self._out = [item for item in self._out if item[0] > got]
        if stopped := box.get("stopped"):
            return self.end(STOPPED.get(stopped, STOPPED["flood"]))
        for number, text in sent:
            if self.status not in {"open", "closing"}:
                return None
            if number > self._seen:
                self._seen = number
                self._home.changed()
                self._read(text)
        return None

    def _read(self, text: str) -> None:
        if not self._within("messages") or len(text) > MAX_MESSAGE:
            return self.end(STOPPED["flood"])
        try:
            message = json.loads(text)
            json.dumps(message, ensure_ascii=False).encode()  # half of a character would stop the page that shows it
        except (ValueError, RecursionError):
            message = None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._refuse("A message that is not JSON-RPC")
        method, params, number = message.get("method"), message.get("params"), message.get("id")
        params = params if isinstance(params, dict) else {}
        if not isinstance(method, str):
            if number == "goodbye" and self.status == "closing":
                self._goodbye.set()
            return None  # an answer to nothing
        if self.status == "closing":
            return None
        if "id" not in message:
            return self._notified(method, params)
        if isinstance(number, bool) or not isinstance(number, str | int) or len(str(number)) > 200:
            return self._refuse("A request without a usable ID")
        return self._asked(number, method, params)

    def _refuse(self, what: str) -> None:
        self._refusals += 1
        self._note(f"Refused: {what}")
        if self._refusals > MAX_REFUSED:
            self.end("It sent too many messages that are not allowed, so it was closed.")

    def _note(self, text: str, call: ToolCall | None = None) -> None:
        self._steps.append(AppStep(_cut(text, 500), call))
        self._count += 1
        self._home.changed()

    def _within(self, what: str) -> bool:
        times, now = self._times[what], time.monotonic()
        while times and now - times[0] > 60:
            times.popleft()
        times.append(now)
        return len(times) <= PER_MINUTE[what]

    def _notified(self, method: str, params: dict[str, Any]) -> None:
        match method:
            case "ui/notifications/initialized" if self._greeted and not self._ready:
                self._ready = True
                self._send({"method": "ui/notifications/tool-input", "params": {"arguments": self.call.arguments}})
                self._send({"method": "ui/notifications/tool-result", "params": self.source.result})
            case "notifications/message" if self._ready:
                data = params.get("data")
                said = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                self._note(f"Log: {_cut(said, 500)}")
            case "notifications/cancelled":
                if task := self._work.get(json.dumps(params.get("requestId"))):
                    task.cancel()
            case "ui/notifications/size-changed" | "ui/notifications/request-teardown":
                pass  # the first one is done in the browser. The second one is a wish, and the person has a button.
            case _:
                self._refuse(_name(method))

    def _asked(self, number: str | int, method: str, params: dict[str, Any]) -> None:
        """A request. Those that need time run as a task, so the next message does not wait for them."""
        match method:
            case "ping":
                return self._answer(number, {})
            case "ui/initialize" if not self._greeted:
                self._greeted = True
                return self._answer(number, self._hello())
            case "ui/request-display-mode":
                return self._answer(number, {"mode": "inline"})
        work: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
            "tools/call": self._call,
            "resources/read": self._resource,
            "ui/open-link": self._link,
            "ui/message": self._message,
        }
        key = json.dumps(number)
        if method not in work or not self._ready:
            self._refuse(_name(method))
            why = "This host does not offer this." if method not in work else "Send ui/notifications/initialized first."
            return self._error(number, -32601 if method not in work else -32600, why)
        if key in self._work or len(self._work) >= MAX_WAITING:
            self._refuse(f"{method}, too many at the same time")
            return self._error(number, -32000, "Too many requests at the same time.")

        async def run() -> None:
            mine = asyncio.current_task()
            answer: dict[str, Any] | Answered
            if self._work.get(key) is not mine:
                return  # the app ended before this began
            try:
                answer = await work[method](params)
            except Answered as error:
                answer = error
            except asyncio.CancelledError:
                answer = Answered(-32000, "The request was cancelled.")
            except Exception as error:  # the app gets a short text, and the person can read the rest in the list
                self._note(f"{method} failed: {self._home.clean(explain(error)[1])}")
                answer = Answered(-32000, "The request failed.")
            if self._work.get(key) is not mine:
                return  # the frame that asked is gone
            del self._work[key]
            if isinstance(answer, Answered):
                self._error(number, answer.code, str(answer))
            elif len(json.dumps(answer)) > MAX_ANSWER:
                self._error(number, -32000, "The answer is too large for this host.")
            else:
                self._answer(number, answer)

        self._work[key] = asyncio.create_task(run())
        self._home.changed()
        return None

    def _answer(self, number: str | int, result: dict[str, Any]) -> None:
        self._send({"id": number, "result": result})

    def _error(self, number: str | int, code: int, text: str) -> None:
        self._send({"id": number, "error": {"code": code, "message": text}})

    # What an app may ask for ----------------------------------------------------------------------------------

    def _hello(self) -> dict[str, Any]:
        tool = self.source.tool
        about = {"name": tool.name, "title": tool.title, "description": tool.description}
        given = {"connectDomains": self.allowed.connect, "resourceDomains": self.allowed.resource}
        return {
            "protocolVersion": apps.VERSION,
            "hostInfo": {"name": "mcp-playground", "version": "2"},
            "hostCapabilities": {
                "openLinks": {},
                "serverTools": {},
                "serverResources": {},
                "logging": {},
                "message": {"text": {}},
                "sandbox": {"csp": {name: list(names) for name, names in given.items()}},
            },
            # Nothing about the person or the computer, such as the language or the time zone.
            "hostContext": {
                "toolInfo": {"tool": about | {"inputSchema": tool.input_schema}},
                "theme": self.theme,
                "styles": {"variables": STYLE},
                "displayMode": "inline",
                "availableDisplayModes": ["inline"],
                "containerDimensions": {"maxHeight": apps.HIGHEST},
                "platform": "web",
            },
        }

    async def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        """A tool of the same server, with the same rule as for a call by the model."""
        name, arguments = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise Answered(-32602, "tools/call needs a name and arguments.")
        info = next((t for t in self.connection.view.tools if t.name == name), None)
        if info is None or not info.for_app:
            self._refuse(f"tools/call for {_name(name)}")
            raise Answered(-32602, "There is no such tool for an app.")
        self._limit("calls")
        call_id, now = self._home.new_id(), datetime.now(UTC)
        call = ToolCall(call_id, self.call.server, name, arguments, "app", "running", now, kind_of(info))
        self._note("", call)
        result = await self._home.run(self, call, info)
        call = self._home.call(call.id) or call
        if result is not None:
            return result.model_dump(mode="json", by_alias=True, exclude_none=True)
        text = {
            "declined": "The person declined this call, so it did not run.",
            "cancelled": "The person stopped this call.",
        }.get(call.status, call.error or "The call failed.")
        return {"content": [{"type": "text", "text": text}], "isError": True}

    async def _resource(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri or len(uri) > 2000:
            raise Answered(-32602, "resources/read needs an address.")
        self._limit("reads")
        self._note(f"Read {_cut(uri, 300)}")
        result = await self.connection.read_raw(uri, READ_LIMIT)
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)

    async def _link(self, params: dict[str, Any]) -> dict[str, Any]:
        url = params.get("url")
        try:
            url = check_url(url if isinstance(url, str) and len(url) <= 4000 else "")
        except Refused as error:
            self._refuse(f"ui/open-link. {error}")
            raise Answered(-32602, str(error)) from error
        about = f"The app of the tool {self.call.tool} wants to open this page."
        if await self.ask(Ask("", "link", self.call.server, self.call.id, about, url=url)):
            self._note(f"You opened {_cut(url, 300)}")
            return {}
        self._note(f"You did not open {_cut(url, 300)}")
        raise Answered(-32000, "The person did not open the link.")

    async def _message(self, params: dict[str, Any]) -> dict[str, Any]:
        """The text goes into the message box as a draft. The person sends it, or not."""
        said = params.get("content")
        parts = said if isinstance(said, list) else [said]  # the text of the specification has one, its schema a list
        texts = [p.get("text") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
        good = params.get("role") == "user" and len(texts) == len(parts) and all(isinstance(t, str) for t in texts)
        text = "\n\n".join(texts).strip() if good else ""  # type: ignore[arg-type]
        if not text or len(text) > LONG:
            raise Answered(-32602, f"ui/message needs a text of the user, with at most {LONG} characters.")
        allowed = await self.ask(Ask("", "message", self.call.server, self.call.id, text))
        self._note("You took its message into the message box" if allowed else "You did not take its message")
        return {} if allowed else {"isError": True}

    def _limit(self, what: str) -> None:
        if not self._within(what):
            self._refuse(f"more than {PER_MINUTE[what]} {what} in a minute")
            raise Answered(-32000, f"The limit is {PER_MINUTE[what]} {what} in a minute.")

    async def ask(self, ask: Ask) -> bool:
        """Put one question to the person. An app has only one at a time."""
        if self.status != "open":
            raise Answered(-32000, "The app has ended.")
        if self._asks:
            raise Answered(-32000, "Another question of this app is open.")
        self._limit("questions")
        ask = replace(ask, id=self._home.asks.new_id(), app=True)
        self._asks.add(ask.id)
        try:
            return (await self._home.asks.ask(ask)).action == "accept"
        finally:
            self._asks.discard(ask.id)


class Apps:
    """The open apps of one session. Pages call the methods in the first part, and the work happens on the loop."""

    def __init__(self, space: Workspace) -> None:
        self._space = space
        self._open: dict[str, App] = {}

    def views(self) -> list[AppView]:
        return [app.view() for app in list(self._open.values())]

    @property
    def busy(self) -> bool:
        return any(app.busy for app in list(self._open.values()))

    def show(self, call_id: str) -> None:
        """Start the app of a finished call. Only a click of the person leads here."""
        call = self.call(call_id)
        if call is None or call.app is None or call.caller == "app":
            raise Refused("This call has no app.")
        connection = self._space.connection(call.server)
        if connection is None or connection.view.status != "ready":
            raise Refused(f"{call.server} is not connected, so its app cannot be read.")

        async def work() -> None:
            old = next((app for app in self._open.values() if app.call.id == call_id), None)
            if old and old.status != "ended":
                return
            if old:
                del self._open[old.id]
            used = {app.slot for app in self._open.values()}
            slot = next((n for n in range(MAX_OPEN) if n not in used), None)
            if slot is None:
                raise Refused(f"{MAX_OPEN} apps are open. Close one first.")
            app = App(self.new_id(), slot, call, connection, self)
            self._open[app.id] = app
            self._space.keep_task(asyncio.create_task(app.load()))
            self.changed()

        self._space.do(work())

    def take(self, app_id: str, box: Any) -> None:
        async def work() -> None:
            if app := self._open.get(app_id):
                app.take(box)

        if box:
            self._space.do(work())

    def allow(self, app_id: str) -> None:
        async def work() -> None:
            if app := self._open.get(app_id):
                self._space.keep_task(asyncio.create_task(app.allow()))

        self._space.do(work())

    def close(self, app_id: str) -> None:
        async def work() -> None:
            if app := self._open.get(app_id):
                self._leave(app, "The person closed it.")

        self._space.do(work())

    def draw(self, page: str, theme: str) -> None:
        """The page that is drawn now, and its colors. An app lives on one page, and ends when the person leaves it."""
        if all(page_of(app.call) == page and app.theme == theme for app in list(self._open.values())):
            return

        async def work() -> None:
            self.end(lambda app: page_of(app.call) != page)
            for app in self._open.values():
                app.set_theme(theme)

        self._space.do(work())

    # On the loop ----------------------------------------------------------------------------------------------

    def end(self, which: Callable[[App], bool]) -> None:
        """At once. For apps whose frame is already gone."""
        for app in [app for app in self._open.values() if which(app)]:
            app.end("")
            del self._open[app.id]
        self.changed()

    def leave(self, which: Callable[[App], bool], reason: str, keep: bool = False) -> None:
        """The apps hear of it first. With `keep`, the page then says why the app has ended."""
        for app in list(self._open.values()):
            if which(app):
                self._leave(app, reason, keep)

    def _leave(self, app: App, reason: str, keep: bool = False) -> None:
        async def work() -> None:
            await app.say_goodbye(reason)
            app.end(reason if keep else "")
            if not keep:
                self._open.pop(app.id, None)
            self.changed()

        self._space.keep_task(asyncio.create_task(work()))

    @property
    def asks(self) -> Asks:
        return self._space.questions

    def changed(self) -> None:
        self._space.changed()

    def new_id(self) -> str:
        return self._space.new_id("a")

    def clean(self, text: str) -> str:
        return _cut(self._space.clean(text), 300)

    def call(self, call_id: str) -> ToolCall | None:
        return self._space.call(call_id)

    def note(self, call_id: str, facts: dict[str, Any]) -> None:
        """What is known about the page of the app goes into the call that it belongs to."""
        if (call := self.call(call_id)) and call.app:
            self._space.keep(replace(call, app=replace(call.app, facts=facts)))

    async def run(self, app: App, call: ToolCall, info: ToolInfo) -> mcp.CallToolResult | None:
        return await self._space.carry_out(call, info, app.connection, app.ask)


def page_of(call: ToolCall) -> str:
    return "tools" if call.caller == "person" else "chat"


def _cut(text: str, limit: int) -> str:
    return visible(text if len(text) <= limit else f"{text[:limit]} (cut)", lines=False)


def _name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_/.-]", "?", text[:80])
