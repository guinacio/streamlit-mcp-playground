"""MCP Apps without a browser: what a tool and its page say, and what the host answers to an app."""

from __future__ import annotations

import itertools
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from streamlit_mcp_playground import agent, apps, bridge, render_apps
from streamlit_mcp_playground.sandbox import Sandbox, connections, domains, policy
from streamlit_mcp_playground.security import Refused
from streamlit_mcp_playground.types import Answer, Domains, ToolCall
from streamlit_mcp_playground.workspaces import Workspace

from .conftest import connect, finished, python_server, until

SERVER = python_server("apps", str(Path(__file__).parent / "servers" / "apps.py"))


class View:
    """The frame of one app, as `assets/app.js` reports it."""

    def __init__(self, space: Workspace, tool: str = "view", start: bool = True, **arguments: str) -> None:
        self.space, self.mount = space, "frame-1"
        self.number, self.ids = itertools.count(1), itertools.count(100)
        self.got = 0
        self.call = finished(space, space.run_tool("apps", tool, arguments)).id
        space.apps.show(self.call)
        self.id = until(lambda: next((a.id for a in space.apps.views() if a.call.id == self.call), None))
        until(lambda: self.view.status != "loading")
        if start:
            self.hello()

    @property
    def view(self):
        return next((a for a in self.space.apps.views() if a.id == self.id), None)

    def report(self, *texts: str, **more: object) -> None:
        out = [[next(self.number), text] for text in texts]
        self.space.apps.take(self.id, {"mount": self.mount, "got": self.got, "stopped": "", "out": out} | more)

    def send(self, **message: object) -> None:
        self.report(json.dumps({"jsonrpc": "2.0"} | message))

    def request(self, method: str, **params: object) -> int:
        number = next(self.ids)
        self.send(id=number, method=method, params=params)
        return number

    def messages(self) -> list[dict]:
        return [message for _, message in self.view.messages]

    def answer(self, number: int) -> dict:
        return until(lambda: next((m for m in self.messages() if m.get("id") == number and "method" not in m), None))

    def ask(self, method: str, **params: object) -> dict:
        return self.answer(self.request(method, **params))

    def hello(self) -> dict:
        found = self.ask("ui/initialize", appInfo={}, appCapabilities={}, protocolVersion="x")["result"]
        self.send(method="ui/notifications/initialized")
        return found

    def goodbye(self) -> dict:
        """The app hears that it ends, and is done."""
        bye = until(lambda: next((m for m in self.messages() if m.get("method") == "ui/resource-teardown"), None))
        self.send(id=bye["id"], result={})
        return bye

    def reply(self, action: str = "accept"):
        ask = until(lambda: next((a for a in self.space.asks() if a.app), None))
        self.space.answer(Answer(ask.id, action))
        return ask


@pytest.fixture
def ready(space: Workspace) -> Workspace:
    connect(space, SERVER)
    return space


def changed(space: Workspace) -> object:
    return finished(space, space.run_tool("apps", "changes", {})).structured["result"]


# What a server says -------------------------------------------------------------------------------------------


def test_the_metadata_of_tools(ready: Workspace) -> None:
    tools = {t.name: t for t in ready.server("apps").tools}
    assert tools["view"].app == tools["old_form"].app == "ui://t/view"
    assert tools["http_page"].app is tools["odd_meta"].app is tools["change"].app is None
    assert (tools["view"].for_model, tools["view"].for_app) == (True, True)
    assert (tools["for_the_app"].for_model, tools["for_the_app"].for_app) == (False, True)
    offered = {o.info.name for o in agent.offer([ready.connection("apps")])}
    assert "for_the_model" in offered
    assert "for_the_app" not in offered


def test_the_client_says_that_it_shows_apps(ready: Workspace) -> None:
    assert finished(ready, ready.run_tool("apps", "sees", {})).structured == {"result": True}


@pytest.mark.parametrize(
    ("tool", "text"),
    [("wrong", "type text/html;profile=mcp-app"), ("big", "too large"), ("missing", "could not be read")],
)
def test_a_page_that_cannot_be_used(ready: Workspace, tool: str, text: str) -> None:
    view = View(ready, tool, start=False).view
    assert view.status == "ended"
    assert text in view.why


def test_a_page_can_come_as_bytes(ready: Workspace) -> None:
    assert View(ready, "bytes").view.status == "open"


def test_domains_are_checked_and_shown(ready: Workspace) -> None:
    app = View(ready, "wants")
    assert app.view.wants == Domains(connect=("https://good.example.com", "wss://s.example.com"))
    assert not app.view.allowed
    facts = ready.call(app.call).app.facts
    assert facts["asks for, but never gets"] == ["camera", "frameDomains"]
    assert len(facts["sha256"]) == 64
    assert facts["allowed"] == []
    ready.apps.allow(app.id)
    app.goodbye()
    until(lambda: app.view.allowed == app.view.wants)
    assert app.view.mount is None  # it starts again, in a new frame with the new policy
    html = app.messages()[0]["params"]["html"]
    assert "connect-src https://good.example.com wss://s.example.com;" in html
    assert ready.call(app.call).app.facts["allowed"] == ["https://good.example.com", "wss://s.example.com"]
    app.send(method="ui/notifications/size-changed")  # a late report of the old frame
    assert app.view.mount is None


@pytest.mark.parametrize(
    "value",
    ["https://a.example.com 'unsafe-eval'", "https://a.example.com;", "https://*", "*", "data:", "http://a.example.com",
     "https://localhost", "https://10.0.0.1", "https://[::1]", "https://printer.local", "https://a.example.com/path",
     "https://user@a.example.com", "https://a.example.com:99999999", "https://2130706433", "https://a.example.com\n"],
)  # fmt: skip
def test_a_domain_that_is_not_one(value: str) -> None:
    assert domains([value]) == ()


def test_the_policy_comes_first_and_keeps_the_doctype() -> None:
    rules = f'<meta http-equiv="Content-Security-Policy" content="{policy(Domains())}">'
    assert apps.with_policy("\n<!DOCTYPE html>\n<html>x", Domains()) == f"\n<!DOCTYPE html>{rules}\n<html>x"
    assert apps.with_policy("<script>1</script>", Domains()) == f"<!doctype html>{rules}<script>1</script>"
    evil = "<!-- <!doctype html> --><script>1</script>"
    assert apps.with_policy(evil, Domains()).startswith(f"<!doctype html>{rules}")
    assert '"' not in policy(Domains(("https://a.example.com",), ("https://b.example.com",)))
    assert connections(Domains(("wss://a.example.com",))) == '("https://a.example.com");webrtc=block'


# The place ----------------------------------------------------------------------------------------------------


def test_where_apps_can_run() -> None:
    local = Sandbox(shared=False, env={})
    assert local.origin_for("localhost:8501") == f"http://127.0.0.1:{local.port}"
    assert local.origin_for("127.0.0.1:8501") == f"http://localhost:{local.port}"
    assert local.origin_for("[::1]:8501") is local.origin_for("evil.example:80") is local.origin_for("") is None
    assert "http://localhost" in local.why_not("[::1]:8501")
    assert local.url("http://localhost:1/; x", Domains()) is None
    local.close()
    alone = Sandbox(shared=True, env={})
    assert alone.origin_for("localhost:8501") is None
    assert "MCP_PLAYGROUND_APPS_ORIGIN" in alone.why_not("play.example.com")
    broken = Sandbox(shared=True, env={"MCP_PLAYGROUND_APPS_ORIGIN": "https://a.example.com/x y"})
    assert broken.origin_for("play.example.com") is None


def test_a_shared_copy_with_a_second_name() -> None:
    from .conftest import free_port

    env = {"MCP_PLAYGROUND_APPS_ORIGIN": "https://Apps.example.com/", "MCP_PLAYGROUND_APPS_PORT": str(free_port())}
    made = Sandbox(shared=True, address="127.0.0.1", env=env)
    assert made.origin_for("play.example.com") == "https://apps.example.com"
    assert made.origin_for("apps.example.com:8501") is None  # the same name gives no protection
    assert "two different" in made.why_not("apps.example.com")
    taken = Sandbox(shared=True, address="127.0.0.1", env=env)
    assert "could not be opened" in taken.why_not("play.example.com")
    made.close()


# The conversation ---------------------------------------------------------------------------------------------


def test_the_start(ready: Workspace) -> None:
    app = View(ready, start=False, text="hi")
    assert [m["method"] for m in app.messages()] == ["ui/notifications/sandbox-resource-ready"]
    early = app.request("tools/call", name="changes")
    assert "error" in app.answer(early)
    hello = app.hello()
    assert hello["protocolVersion"] == "2026-01-26"
    assert set(hello["hostCapabilities"]) == {
        "openLinks",
        "serverTools",
        "serverResources",
        "logging",
        "message",
        "sandbox",
    }
    assert not {"locale", "timeZone", "userAgent"} & set(hello["hostContext"])
    assert hello["hostContext"]["toolInfo"]["tool"]["name"] == "view"
    after = [m for m in app.messages() if "method" in m][1:]
    assert [m["method"] for m in after] == ["ui/notifications/tool-input", "ui/notifications/tool-result"]
    assert after[0]["params"] == {"arguments": {"text": "hi"}}
    assert after[1]["params"]["structuredContent"] == {"text": "hi"}
    app.send(method="ui/notifications/initialized")  # a second time says nothing new
    assert len([m for m in app.messages() if m.get("method") == "ui/notifications/tool-input"]) == 1
    assert app.ask("ping")["result"] == {}
    assert app.ask("ui/request-display-mode", mode="fullscreen")["result"] == {"mode": "inline"}


@pytest.mark.parametrize(
    "method",
    ["ui/update-model-context", "sampling/createMessage", "ui/download-file", "tools/list", "initialize", "roots/list",
     "ui/notifications/sandbox-proxy-ready", "x" * 5000],
)  # fmt: skip
def test_what_is_not_offered(ready: Workspace, method: str) -> None:
    app = View(ready)
    assert app.ask(method)["error"]["code"] == -32601
    assert app.view.steps[-1].text.startswith("Refused: ")
    assert len(app.view.steps[-1].text) < 200


@pytest.mark.parametrize(
    "text", ["null", "[]", "{", "5", '{"method": "ping"}', "[" * 100_000, '{"jsonrpc":"2.0","id":true,"method":"ping"}']
)
def test_a_message_that_is_none(ready: Workspace, text: str) -> None:
    app = View(ready)
    app.report(text)
    assert app.view.status == "open"
    assert "Refused" in app.view.steps[-1].text
    for _ in range(bridge.MAX_REFUSED):
        app.report(text)
    assert app.view.status == "ended"
    assert "not allowed" in app.view.why


def test_reports_that_come_twice_or_late(ready: Workspace) -> None:
    app = View(ready)
    text = json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "once"}})
    box = {"mount": app.mount, "got": 0, "stopped": "", "out": [[50, text]]}
    ready.apps.take(app.id, box)
    ready.apps.take(app.id, box)
    assert [s.text for s in app.view.steps] == ["Log: once"]
    assert app.view.seen == 50
    before = len(app.messages())
    app.got = app.view.messages[-1][0]
    app.report()
    assert (before > 0, app.messages()) == (True, [])
    for odd in (None, 5, {}, {"mount": 5}, {"mount": "x", "got": "1", "out": []}, {"mount": app.mount, "got": 0}):
        ready.apps.take(app.id, odd)
    assert app.view.status == "open"
    # A frame that Streamlit made again gets the page again, and starts from the beginning.
    app.mount, app.got, app.number = "frame-2", 0, itertools.count(1)
    app.report()
    assert app.messages()[0]["method"] == "ui/notifications/sandbox-resource-ready"
    app.hello()
    ready.apps.take(app.id, box)  # the old one
    assert app.view.mount == "frame-2"


# Tools --------------------------------------------------------------------------------------------------------


def test_a_call_follows_the_rule_for_the_model(ready: Workspace) -> None:
    app = View(ready)
    assert app.ask("tools/call", name="changes")["result"]["structuredContent"] == {"result": []}  # read only
    number = app.request("tools/call", name="change", arguments={"what": "a"})
    ask = app.reply("decline")
    assert (ask.kind, ask.tool.name, ask.arguments, ask.app) == ("approval", "change", {"what": "a"}, True)
    declined = app.answer(number)["result"]
    assert declined["isError"] and "declined" in declined["content"][0]["text"]
    assert changed(ready) == []
    number = app.request("tools/call", name="change", arguments={"what": "b"})
    app.reply()
    assert app.answer(number)["result"]["content"][0]["text"] == "changed b"
    assert changed(ready) == ["b"]
    calls = [s.call for s in app.view.steps if s.call]
    assert [(c.tool, c.caller, c.status, c.asked) for c in calls] == [
        ("changes", "app", "done", False), ("change", "app", "declined", True), ("change", "app", "done", True),
    ]  # fmt: skip
    ready.policy = "always"
    number = app.request("tools/call", name="changes")
    app.reply("decline")
    assert app.answer(number)["result"]["isError"]
    ready.policy = "never"
    assert app.ask("tools/call", name="change", arguments={"what": "c"})["result"]["content"][0]["text"] == "changed c"
    assert [c["tool"] for c in json.loads(ready.export())["app_calls"]].count("change") == 3


@pytest.mark.parametrize("name", ["for_the_model", "nothing", 5, None])
def test_a_tool_that_is_not_for_apps(ready: Workspace, name: object) -> None:
    app = View(ready)
    ready.policy = "never"
    assert app.ask("tools/call", name=name)["error"]["code"] == -32602
    assert app.ask("tools/call", name="for_the_app")["result"]["content"][0]["text"] == "app only"


def test_a_tool_of_another_server(ready: Workspace) -> None:
    ready.add_example()
    until(lambda: ready.server("library").status == "ready")
    app = View(ready)
    ready.policy = "never"
    assert "error" in app.ask("tools/call", name="cancel_hold", arguments={"hold_id": 51})


def test_a_call_that_fails(ready: Workspace) -> None:
    app = View(ready)
    found = app.ask("tools/call", name="fails")["result"]
    assert found["isError"]


def test_one_question_at_a_time_and_not_too_many(ready: Workspace) -> None:
    app = View(ready)
    first = app.request("tools/call", name="change", arguments={"what": "first"})
    until(ready.asks)
    assert "Another question" in app.ask("tools/call", name="change")["result"]["content"][0]["text"]
    assert "Another question" in app.ask("ui/open-link", url="https://example.com")["error"]["message"]
    assert len(ready.asks()) == 1
    app.reply("decline")
    app.answer(first)
    for _ in range(bridge.PER_MINUTE["questions"] - 1):
        number = app.request("ui/open-link", url="https://example.com")
        app.reply("decline")
        app.answer(number)
    assert "limit" in app.ask("ui/open-link", url="https://example.com")["error"]["message"]
    assert not ready.asks()


def test_too_many_calls(ready: Workspace) -> None:
    app = View(ready)
    found = [app.ask("tools/call", name="changes") for _ in range(bridge.PER_MINUTE["calls"] + 1)]
    assert "limit" in found[-1]["error"]["message"]
    assert "result" in found[-2]
    many = [app.request("resources/read", uri="data://plain") for _ in range(bridge.MAX_WAITING + 3)]
    assert app.answer(many[0])


def test_a_flood_ends_the_app(ready: Workspace) -> None:
    app = View(ready)
    for _ in range(bridge.PER_MINUTE["messages"] + 1):
        if app.view.status == "open":
            app.send(id=1, method="ping")
    assert app.view.status == "ended"
    app = View(ready)
    app.report("x" * (bridge.MAX_MESSAGE + 1))
    assert app.view.status == "ended"
    app = View(ready)
    app.report(stopped="browser")
    assert "browser cannot" in app.view.why


def test_a_changed_tool_after_the_question(ready: Workspace) -> None:
    app = View(ready)
    number = app.request("tools/call", name="change")
    until(ready.asks)
    connection = ready.connection("apps")
    changed_tools = tuple(replace(t, read_only=True) if t.name == "change" else t for t in connection.view.tools)
    connection.view = replace(connection.view, tools=changed_tools)
    app.reply()
    assert "changed this tool" in app.answer(number)["result"]["content"][0]["text"]
    assert changed(ready) == []


def test_a_call_that_the_app_or_the_person_stops(ready: Workspace) -> None:
    app = View(ready)
    number = app.request("tools/call", name="slow")
    call = until(lambda: next((s.call for s in app.view.steps if s.call and s.call.status == "running"), None))
    app.send(method="notifications/cancelled", params={"requestId": number})
    assert "error" in app.answer(number)
    assert finished(ready, call.id).status == "cancelled"
    number = app.request("tools/call", name="slow")
    call = until(lambda: next((s.call for s in app.view.steps if s.call and s.call.status == "running"), None))
    ready.cancel_call(call.id)
    assert "error" in app.answer(number)
    assert finished(ready, call.id).status == "cancelled"


# Resources, links and messages --------------------------------------------------------------------------------


def test_reading_a_resource(ready: Workspace) -> None:
    app = View(ready)
    assert app.ask("resources/read", uri="data://plain")["result"]["contents"][0]["text"] == "some data"
    assert "too large" in app.ask("resources/read", uri="data://large")["error"]["message"]
    assert "error" in app.ask("resources/read", uri="data://nothing")
    assert "error" in app.ask("resources/read", uri=5)
    assert any(s.text == "Read data://plain" for s in app.view.steps)


def test_a_link_always_asks(ready: Workspace) -> None:
    app = View(ready)
    ready.policy = "never"
    number = app.request("ui/open-link", url="https://example.com/a?b")
    ask = app.reply()
    assert (ask.kind, ask.url) == ("link", "https://example.com/a?b")
    assert app.answer(number)["result"] == {}
    number = app.request("ui/open-link", url="https://example.com")
    app.reply("decline")
    assert app.answer(number)["error"]["code"] == -32000
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "https://a@b.example", "", 5, "https://" + "x" * 5000):
        assert "error" in app.ask("ui/open-link", url=bad)
    assert not ready.asks()


def test_a_message_for_the_model(ready: Workspace) -> None:
    app = View(ready)
    ready.policy = "never"
    block = {"type": "text", "text": "hello model"}
    for content in (block, [block]):  # the specification has the first form, the published schema the second
        number = app.request("ui/message", role="user", content=content)
        ask = app.reply()
        assert (ask.kind, ask.message) == ("message", "hello model")
        assert app.answer(number)["result"] == {}
    number = app.request("ui/message", role="user", content=block)
    app.reply("decline")
    assert app.answer(number)["result"] == {"isError": True}
    odd = [{"type": "image", "data": "x"}, {"type": "text", "text": 5}, {"type": "text", "text": "x" * 5000}, []]
    for role, content in [("assistant", block), *(("user", one) for one in odd)]:
        assert "error" in app.ask("ui/message", role=role, content=content)
    assert not ready.turns()  # nothing was sent


# The end ------------------------------------------------------------------------------------------------------


def test_closing_says_goodbye(ready: Workspace) -> None:
    app = View(ready)
    app.request("tools/call", name="change")
    until(ready.asks)
    ready.apps.close(app.id)
    bye = until(lambda: next((m for m in app.messages() if m.get("method") == "ui/resource-teardown"), None))
    assert app.view.status == "closing"
    until(lambda: not ready.asks())
    app.send(id=bye["id"], result={})
    until(lambda: app.view is None)
    assert changed(ready) == []
    app = View(ready)
    began = time.monotonic()
    ready.apps.close(app.id)  # no answer
    until(lambda: app.view is None)
    assert time.monotonic() - began < bridge.GOODBYE + 1


@pytest.mark.parametrize("way", ["leave", "disconnect", "close"])
def test_what_ends_with_the_app(ready: Workspace, way: str) -> None:
    app = View(ready)
    app.request("tools/call", name="change")
    until(ready.asks)
    {
        "leave": lambda: ready.apps.draw("chat", "light"),
        "disconnect": lambda: ready.disconnect("apps"),
        "close": lambda: ready.apps.close(app.id),
    }[way]()
    until(lambda: not ready.asks())
    if way == "disconnect":
        assert app.goodbye()["params"]["reason"] == "apps was disconnected."
        until(lambda: app.view.status == "ended")
        assert (app.view.status, app.view.why) == ("ended", "apps was disconnected.")
        with pytest.raises(Refused):
            ready.apps.show(app.call)
    else:
        until(lambda: app.view is None)
        assert changed(ready) == []


def test_three_at_most_and_each_keeps_its_place(ready: Workspace) -> None:
    views = [View(ready) for _ in range(bridge.MAX_OPEN)]
    assert [v.view.slot for v in views] == [0, 1, 2]
    with pytest.raises(Refused, match="Close one first"):
        View(ready)
    ready.apps.show(views[0].call)  # is open already
    assert len(ready.apps.views()) == 3
    ready.apps.close(views[1].id)
    views[1].send(id="goodbye", result={})
    until(lambda: views[1].view is None)
    assert View(ready).view.slot == 1
    assert views[2].view.slot == 2


def test_an_app_that_never_starts(ready: Workspace, monkeypatch) -> None:
    monkeypatch.setattr(bridge, "START_LIMIT", 0.3)
    app = View(ready, "silent", start=False)
    until(lambda: app.view.status == "ended")
    assert app.view.why == "The app did not start."


def test_the_theme_changes(ready: Workspace) -> None:
    app = View(ready)
    ready.apps.draw("tools", "dark")
    assert app.messages()[-1] == {
        "jsonrpc": "2.0", "method": "ui/notifications/host-context-changed", "params": {"theme": "dark"},
    }  # fmt: skip


def test_only_a_click_on_a_finished_call_starts_an_app(ready: Workspace) -> None:
    plain = finished(ready, ready.run_tool("apps", "changes", {}))
    for call in ("nothing", plain.id):
        with pytest.raises(Refused, match="no app"):
            ready.apps.show(call)
    app = View(ready)
    app.ask("tools/call", name="other")
    call: ToolCall = next(s.call for s in app.view.steps if s.call)
    with pytest.raises(Refused, match="no app"):  # an app does not lead to the next one
        ready.apps.show(call.id)
    assert len(ready.apps.views()) == 1


def test_the_export_has_no_page_and_no_second_copy(ready: Workspace) -> None:
    app = View(ready, text="only-once-please")
    data = json.loads(ready.export())
    assert data["manual_calls"][0]["app"]["resourceUri"] == "ui://t/view"
    assert "result" not in data["manual_calls"][0]["app"]
    assert "<script>" not in ready.export()
    assert app.view


# What the review found ------------------------------------------------------------------------------------------


def test_a_request_in_the_last_report_does_not_run(ready: Workspace) -> None:
    app = View(ready)
    call = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "change"}})
    app.report(call, *["null"] * (bridge.MAX_REFUSED + 1))
    assert app.view.status == "ended"
    time.sleep(0.3)
    assert not ready.asks()
    assert not [s.call for s in app.view.steps if s.call]


def test_an_app_cannot_push_calls_out_of_the_list(ready: Workspace, monkeypatch) -> None:
    monkeypatch.setattr("streamlit_mcp_playground.workspaces.KEPT", 5)
    monkeypatch.setitem(bridge.PER_MINUTE, "calls", 100)
    app = View(ready)
    number = app.request("tools/call", name="change")
    app.reply()
    app.answer(number)
    for _ in range(12):
        app.ask("tools/call", name="changes")
    data = json.loads(ready.export())
    assert [c["tool"] for c in data["manual_calls"]] == ["view"]
    assert [c["tool"] for c in data["app_calls"]] == ["change"] + ["changes"] * 4


def test_clear_tells_the_apps_of_the_chat_only(ready: Workspace) -> None:
    app = View(ready)
    ready.clear()
    time.sleep(0.2)
    assert app.view.status == "open"


def test_a_large_result_and_a_long_list_of_domains(ready: Workspace, monkeypatch) -> None:
    monkeypatch.setattr(bridge, "MAX_ANSWER", 1000)
    app = View(ready, start=False, text="x" * 2000)
    assert "too large" in app.view.why
    assert domains(["no"] * 200 + ["https://a.example.com"]) == ()


def test_names_of_tools_cannot_turn_the_words_around() -> None:
    info = ToolCall("1", "s", "a\u202eb" + "x" * 500, {}, "person", "done", datetime.now(UTC), "read")
    text = str(render_apps.offers([info], "")) + str(render_apps.offers([info], "Not here."))
    assert "\u202e" not in text
    assert "x" * 100 not in text
