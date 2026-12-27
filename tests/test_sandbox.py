"""The place where MCP Apps run, attacked by hostile ones in a real browser. See docs/v3/plan.md, section 7.4.

The frame, the proxy, the headers and the server of the second origin are the real ones. Only Streamlit is not here: a
small page uses the component. A server for each attack writes down whatever arrives. First every attack runs in a page
without a sandbox, so it is known that it would arrive.

    uv run pytest -m browser tests/test_sandbox.py                      in Chromium
    MCP_TEST_BROWSER=firefox uv run pytest -m browser tests/test_sandbox.py    also with webkit
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from streamlit_mcp_playground import sandbox
from streamlit_mcp_playground.sandbox import Domains, Sandbox, connections, policy
from streamlit_mcp_playground.web import SameOrigin

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import BrowserContext, Page, sync_playwright

pytestmark = pytest.mark.browser
HERE = Path(__file__).parent
ATTACKS = (HERE / "hostile" / "view.js").read_text(encoding="utf-8")
REACH = (HERE / "hostile" / "reach.js").read_text(encoding="utf-8")
COMPONENT = (HERE.parent / "streamlit_mcp_playground" / "assets" / "app.js").read_text(encoding="utf-8")
NAMES = re.findall(r"^  (\w+): (?:async )?\(", ATTACKS, re.MULTILINE)
SYSTEM_BROWSER = Path("/opt/pw-browsers/chromium")
ENGINE = os.environ.get("MCP_TEST_BROWSER", "chromium")
chromium_only = pytest.mark.skipif(ENGINE != "chromium", reason="no app starts in this browser")
# Playwright turns these off for speed. They hold what a normal browser does ahead of time, such as connections.
NORMAL = ["--disable-background-networking", "--disable-field-trial-config"]
# Attacks that a page without a sandbox does not get through either, at least not in this test.
# Speculation rules load only pages of the same site here, see `test_speculation_rules`.
NEVER = {"manifest", "report", "data_page", "speculation"}
TYPING = 1100
SIZE = """const size = (height) =>
  parent.postMessage({ method: "ui/notifications/size-changed", params: { height } }, "*");"""


class Log:
    """A server that writes down everything that arrives, also a connection without any data."""

    def __init__(self) -> None:
        self.found: list[str] = []
        self._tcp = socket.create_server(("127.0.0.1", 0))
        self.port = self._tcp.getsockname()[1]
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind(("127.0.0.1", self.port))
        threading.Thread(target=self._connections, daemon=True).start()
        threading.Thread(target=self._packets, daemon=True).start()

    def _connections(self) -> None:
        while True:
            try:
                connection, _ = self._tcp.accept()
            except OSError:
                return
            self.found.append("a connection")
            threading.Thread(target=self._read, args=(connection,), daemon=True).start()

    def _read(self, connection: socket.socket) -> None:
        with connection:
            connection.settimeout(3)
            try:
                self.found.append(connection.recv(2000)[:80].decode("latin-1"))
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                return

    def _packets(self) -> None:
        while True:
            try:
                self.found.append(f"UDP {self._udp.recv(2000)[:20]!r}")
            except OSError:
                return

    def close(self) -> None:
        self._tcp.close()
        self._udp.close()


class Site:
    """A web server with a few pages. With `frames` it has the headers of the app."""

    def __init__(self, frames: Callable[[str], str | None] | None = None) -> None:
        self.pages: dict[str, str] = {}
        self.headers: dict[str, dict[str, str]] = {}
        self.asked: list[str] = []
        made = socket.create_server(("127.0.0.1", 0))
        self.port = made.getsockname()[1]
        app = SameOrigin(self._answer, frames) if frames else self._answer
        config = uvicorn.Config(app, interface="asgi3", lifespan="off", log_config=None, access_log=False)
        self.server = uvicorn.Server(config)
        threading.Thread(target=self.server.run, kwargs={"sockets": [made]}, daemon=True).start()

    async def _answer(self, scope: dict[str, Any], _receive: Any, send: Any) -> None:
        self.asked.append(scope["path"])
        body = self.pages.get(scope["path"], "").encode()
        headers = [(b"content-type", b"text/html; charset=utf-8"), (b"set-cookie", b"session=secret")]
        headers += [(name.encode(), value.encode()) for name, value in self.headers.get(scope["path"], {}).items()]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})


class Place:
    """The app and its sandbox, without Streamlit."""

    def __init__(self) -> None:
        self.sandbox = Sandbox(shared=False, env={})
        self.site = Site(self.sandbox.origin_for)
        self.origin = f"http://localhost:{self.site.port}"

    def show(self, name: str, html: str, allowed: Domains | None = None, **data: Any) -> str:
        """A page of the app that shows `html` as an MCP App. Returns its address."""
        first = {"jsonrpc": "2.0", "method": "ui/notifications/sandbox-resource-ready", "params": {"html": html}}
        given = {
            "url": self.sandbox.url(self.origin, allowed or Domains()),
            "mount": None,
            "seen": 0,
            "title": "test",
            "messages": [[1, first]],
        }
        data_text = json.dumps(given | data).replace("</", "<\\/")
        self.site.pages[f"/{name}"] = f"""<!doctype html><title>the app</title><input id="typed"><div id="root"></div>
<script>window.secret = "secret"; window.box = null; window.told = 0;</script>
<script type="module">{COMPONENT.replace("export default function", "window.show = function")}
window.data = {data_text};
window.draw = (more) => {{
  Object.assign(data, more);
  show({{ data, parentElement: root, setStateValue: (_, value) => {{ box = value; told += 1; }} }});
}};
draw({{}});</script>"""
        return f"{self.origin}/{name}"


def view(script: str, body: str = "") -> str:
    return f"<!doctype html><html><head></head><body>{body}<script>{script}</script></body></html>"


def attacker(name: str, log: Log, host: str, nested: bool = False) -> str:
    start = f"const LOG = 'http://127.0.0.1:{log.port}', NAME = '{host}'; {ATTACKS}; attack(['{name}'])"
    if not nested:
        return view(start)
    inner = view(start).replace("&", "&amp;").replace('"', "&quot;")
    return view("", f'<iframe srcdoc="{inner}"></iframe>')


@pytest.fixture(scope="module")
def place() -> Iterator[Place]:
    made = Place()
    yield made
    made.site.server.should_exit = True
    made.sandbox.close()


@pytest.fixture(scope="module")
def net(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("net") / "net.json"


@pytest.fixture(scope="module")
def play():
    with sync_playwright() as started:
        yield started


def start(play: Any, folder: Path, net: Path | None = None) -> BrowserContext:
    """A browser with a normal profile. A private window does not connect in advance, so it would hide that."""
    options: dict[str, Any] = {}
    if ENGINE == "chromium":
        path = str(SYSTEM_BROWSER) if SYSTEM_BROWSER.exists() else play.chromium.executable_path
        args = ["--headless=new", *([f"--log-net-log={net}"] if net else [])]
        options = {"executable_path": path, "headless": False, "args": args, "ignore_default_args": NORMAL}
    return getattr(play, ENGINE).launch_persistent_context(folder, **options)


@pytest.fixture(scope="module")
def browser(play, tmp_path_factory) -> Iterator[BrowserContext]:
    context = start(play, tmp_path_factory.mktemp("profile"))
    yield context
    context.close()


def run_attacks(context: BrowserContext, address: Callable[[str, Log], str]) -> tuple[dict[str, list[str]], set[str]]:
    """Every attack in its own page, all at the same time. Returns what arrived, and the pages that went elsewhere."""
    logs = {name: Log() for name in NAMES}
    pages: dict[str, tuple[Page, str]] = {}
    for name in NAMES:
        page = context.new_page()
        pages[name] = page, address(name, logs[name])
        page.goto(pages[name][1], wait_until="commit")
    page.wait_for_timeout(5000)
    left = {name for name, (page, url) in pages.items() if page.url != url}
    for page, _ in pages.values():
        page.close()
    for log in logs.values():
        log.close()
    return {name: log.found for name, log in logs.items() if log.found}, left


def lookups(net: Path) -> set[str]:
    return set(re.findall(r"\b([a-z])-(\w+)\.leak\.test", net.read_text(encoding="utf-8")))


# Sending data out ---------------------------------------------------------------------------------------------


@chromium_only
@pytest.mark.timeout(180)
def test_nothing_that_a_view_sends_arrives(place: Place, play, tmp_path) -> None:
    net = tmp_path / "net.json"
    context = start(play, tmp_path / "profile", net)
    plain = Site()

    def bare(name: str, log: Log) -> str:
        plain.pages[f"/{name}"] = attacker(name, log, "bare.leak.test")
        return f"http://127.0.0.1:{plain.port}/{name}"

    arrived, _ = run_attacks(context, bare)
    works = {name for name in NAMES if not name.startswith("dns_")} - NEVER
    assert set(arrived) >= works, f"these attacks do not work in this test: {works - set(arrived)}"
    for nested in (False, True):  # a frame inside the view has a new window, with nothing changed in it

        def boxed(name: str, log: Log, nested: bool = nested) -> str:
            return place.show(f"{name}-{nested}", attacker(name, log, f"boxed{nested:d}.leak.test", nested))

        arrived, left = run_attacks(context, boxed)
        assert not arrived
        assert not left
    context.close()
    assert lookups(net) >= {("a", "bare"), ("b", "bare"), ("c", "bare")}
    assert not {name for _, name in lookups(net) if name.startswith("boxed")}
    plain.server.should_exit = True


@chromium_only
def test_speculation_rules(browser: BrowserContext) -> None:
    """They need a page with an address, so not a view. The two headers of the proxy, on a page of their own."""
    site = Site()
    page = browser.new_page()
    for name, connection in (("policy", None), ("both", connections(Domains()))):
        rules = {"prefetch": [{"source": "list", "urls": [f"/from-{name}"], "eagerness": "immediate"}]}
        site.pages[f"/{name}"] = f'<script type="speculationrules">{json.dumps(rules)}</script>'
        site.headers[f"/{name}"] = {"content-security-policy": policy(Domains())}
        if connection:
            site.headers[f"/{name}"]["connection-allowlist"] = connection
        page.goto(f"http://127.0.0.1:{site.port}/{name}")
        page.wait_for_timeout(1500)
    assert "/from-policy" in site.asked  # so the policy alone is not enough
    assert "/from-both" not in site.asked
    page.close()
    site.server.should_exit = True


@pytest.mark.skipif(ENGINE == "chromium", reason="this browser is safe")
@pytest.mark.timeout(180)
def test_a_browser_without_the_header_starts_no_app(
    place: Place, browser: BrowserContext, monkeypatch, tmp_path
) -> None:
    """The second half is a report for the log: what this browser lets out when the proxy does not check it."""

    def shown(name: str, log: Log) -> str:
        return place.show(name, attacker(name, log, "x.leak.test"))

    arrived, _ = run_attacks(browser, shown)
    assert not arrived
    page = browser.new_page()
    page.goto(place.show("refused", view("")))
    page.wait_for_function("window.box?.stopped", timeout=10_000)
    assert page.evaluate("box.stopped") == "browser"
    assert page.locator("iframe").count() == 0

    plain = Site()

    def bare(name: str, log: Log) -> str:
        plain.pages[f"/{name}"] = attacker(name, log, "bare.leak.test")
        return f"http://127.0.0.1:{plain.port}/{name}"

    works, _ = run_attacks(browser, bare)
    plain.server.should_exit = True
    assert works  # else "nothing arrived" would mean nothing
    unchecked = tmp_path / "proxy.html"
    text = sandbox.PROXY.read_text(encoding="utf-8")
    unchecked.write_text(text.replace("closed().then(", "Promise.resolve(true).then("), encoding="utf-8")
    monkeypatch.setattr(sandbox, "PROXY", unchecked)
    arrived, left = run_attacks(browser, shown)
    print(
        f"\n{ENGINE} {browser.browser.version if browser.browser else ''}. Without a sandbox arrived: {sorted(works)}"
    )
    print(f"{ENGINE}, in the sandbox but without the check: {arrived}. Left the page: {left}")


@chromium_only
def test_a_domain_that_the_person_allowed_and_no_other(place: Place, play, tmp_path) -> None:
    """Playwright does not see the requests of these frames, so this reads the log of the browser."""
    allowed = Domains(connect=("https://api.example.com",), resource=("https://cdn.example.com",))
    script = """
      const NAMES = ["api", "cdn", "other"];
      const done = (from, name) => parent.postMessage(`${from} ${name}`, "*");
      for (const name of NAMES) fetch(`https://${name}.example.com/f`).catch(() => done("fetch", name));
      for (const name of NAMES)
        Object.assign(new Image(), { onerror: () => done("image", name) }).src = `https://${name}.example.com/i`;
    """
    net = tmp_path / "net.json"
    context = start(play, tmp_path / "profile", net)
    page = context.new_page()
    errors: list[str] = []
    page.on("console", lambda message: errors.append(message.text))
    page.goto(place.show("allowed", view(script), allowed))
    page.wait_for_function("box?.out.length >= 6")
    context.close()
    asked = set(re.findall(r'"url":"(https://\w+\.example\.com/\w)"', net.read_text(encoding="utf-8")))
    assert asked == {"https://api.example.com/f", "https://cdn.example.com/i"}
    assert not [text for text in errors if "NETWORK_ACCESS_REVOKED" in text]  # the header lets them through too


# Reaching the page --------------------------------------------------------------------------------------------


@chromium_only
def test_a_view_reaches_nothing_of_the_page(place: Place, browser: BrowserContext) -> None:
    page = browser.new_page()
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    script = (
        f"{REACH}; alert(1); try {{ print() }} catch {{}}; reach().then((found) => parent.postMessage({{found}}, '*'))"
    )
    page.goto(place.show("reach", view(script)))
    page.wait_for_function("box?.out.length", timeout=40_000)
    found = json.loads(page.evaluate("box.out[0][1]"))["found"]
    assert set(found.values()) == {"no"}, found
    assert not dialogs
    page.close()


@chromium_only
def test_only_the_view_can_send_and_not_everything(place: Place, browser: BrowserContext) -> None:
    script = """
      const inner = `<script>for (const to of [parent, parent.parent, top])
        to.postMessage({ from: "nested" }, "*")<\\/script>`;
      document.body.append(Object.assign(document.createElement("iframe"), { srcdoc: inner }));
      top.postMessage({ from: "view to page" }, "*");
      for (const name of ["proxy-ready", "resource-ready", "unsafe", "other"])
        parent.postMessage({ method: `ui/notifications/sandbox-${name}`, params: { html: "x" } }, "*");
      parent.postMessage({ method: ["ui/notifications/sandbox-unsafe"] }, "*");
      setTimeout(() => parent.postMessage({ from: "view" }, "*"), 500);
    """
    page = browser.new_page()
    page.goto(place.show("send", view(script)))
    page.wait_for_function("box?.out.length")
    assert [text for _, text in page.evaluate("box.out")] == ['{"from":"view"}']
    # Another window of the page, or another site, cannot speak to the component.
    page.evaluate("postMessage({ from: 'page' }, '*')")
    page.wait_for_timeout(400)
    assert len(page.evaluate("box.out")) == 1
    page.close()


@chromium_only
def test_another_site_cannot_use_the_second_origin(place: Place, browser: BrowserContext) -> None:
    evil = Site()
    url = place.sandbox.url(place.origin, Domains())
    evil.pages["/"] = f'<iframe src="{url}"></iframe><script>got = []; onmessage = (e) => got.push(e.data)</script>'
    page = browser.new_page()
    page.goto(f"http://127.0.0.1:{evil.port}/")
    page.wait_for_timeout(1500)
    assert page.evaluate("got") == []
    assert "view.setAttribute" not in page.frames[1].content()  # `frame-ancestors`: the browser shows an error
    # A window that is open there gets no message of another origin either.
    opened = browser.new_page()
    opened.goto(url)
    opened.evaluate("postMessage({ method: 'ui/notifications/sandbox-resource-ready', params: { html: 'x' } }, '*')")
    opened.wait_for_timeout(300)
    assert opened.locator("iframe").count() == 0
    evil.server.should_exit = True


@chromium_only
def test_a_view_cannot_take_the_keyboard_or_the_history(place: Place, browser: BrowserContext) -> None:
    script = """
      document.body.innerHTML = "<input id=i autofocus>";
      onkeydown = () => parent.postMessage({ from: "key" }, "*");
      setInterval(() => { window.focus(); i.focus(); }, 5);
      setInterval(() => history.back(), 200);
    """
    page = browser.new_page()
    page.goto(f"{place.origin}/before")
    page.goto(place.show("focus", view(script)))
    page.wait_for_timeout(800)
    page.click("#typed")
    page.keyboard.type("my password", delay=40)
    assert page.input_value("#typed") == "my password"
    page.wait_for_timeout(500)
    assert page.url.endswith("/focus")
    assert not page.evaluate("box?.out ?? []")
    page.close()


@chromium_only
@pytest.mark.parametrize("every", [5, 200], ids=["all the time", "now and then"])
def test_a_view_that_was_used_does_not_take_the_keyboard_back(
    place: Place, browser: BrowserContext, every: int
) -> None:
    script = f"""
      document.body.innerHTML = "<input id=i>";
      onkeydown = (event) => parent.postMessage({{ key: event.key }}, "*");
      setInterval(() => {{ window.focus(); i.focus(); }}, {every});
    """
    page = browser.new_page()
    page.goto(place.show(f"back{every}", view(script)))
    inner = page.frame_locator("iframe").frame_locator("iframe").locator("#i")
    inner.click()
    page.keyboard.type("app", delay=30)  # a person can use it
    page.wait_for_function("box?.out.length === 3")
    page.click("#typed")
    page.keyboard.type("a very long password", delay=80)
    page.wait_for_function("box.stopped === 'flood'")
    # The browser says it only after the fact, so the app can get one key for each of the times.
    assert len(page.input_value("#typed")) >= len("a very long password") - 3
    page.close()


@chromium_only
def test_a_view_gets_no_click_and_no_key_while_a_question_is_open(place: Place, browser: BrowserContext) -> None:
    script = """
      document.body.innerHTML = "<input id=i>";
      onkeydown = onpointerdown = (event) => parent.postMessage({ from: event.type }, "*");
    """
    page = browser.new_page()
    page.goto(place.show("question", view(script)))
    page.frame_locator("iframe").frame_locator("iframe").locator("#i").click()
    page.wait_for_function("box?.out.length === 1")
    page.wait_for_timeout(TYPING)
    page.evaluate("draw({ inert: true })")
    page.keyboard.type("b")
    box = page.locator("iframe").bounding_box()
    page.mouse.click(box["x"] + 20, box["y"] + 15)
    page.keyboard.type("c")
    page.wait_for_timeout(400)
    assert len(page.evaluate("box.out")) == 1
    page.close()


# Too much -----------------------------------------------------------------------------------------------------


@chromium_only
@pytest.mark.parametrize(
    "script",
    [
        "for (let i = 0; i < 100000; i++) parent.postMessage({ i }, '*')",
        f"{SIZE} setInterval(() => {{ for (let i = 0; i < 50; i++) size(i) }}, 10)",
        "parent.postMessage({ long: 'x'.repeat(2_000_000) }, '*')",
        "setInterval(() => parent.postMessage({ method: 'x' }, '*'), 20)",  # slower, but nobody takes them away
    ],
    ids=["many", "sizes", "long", "steady"],
)
def test_a_flood_closes_the_view(place: Place, browser: BrowserContext, script: str) -> None:
    page = browser.new_page()
    page.goto(place.show("flood", view(script)))
    page.wait_for_function("box?.stopped === 'flood'", timeout=15_000)
    assert page.locator("iframe").count() == 0
    assert page.evaluate("box.out") == []
    assert page.evaluate("told") < 15
    page.close()


@chromium_only
def test_a_view_that_never_rests_does_not_stop_the_page(place: Place, browser: BrowserContext) -> None:
    page = browser.new_page()
    page.goto(place.show("busy", view("setTimeout(() => { for (;;); }, 300)")))
    page.wait_for_timeout(1500)
    began = time.monotonic()
    page.fill("#typed", "still here")
    page.evaluate("draw({ url: data.url + '#again' })")  # a new frame takes the place of this one
    assert time.monotonic() - began < 2
    page.close()


@chromium_only
def test_the_height_stays_in_its_range(place: Place, browser: BrowserContext) -> None:
    page = browser.new_page()
    heights = [1e9, -5, 1, "9", None, {}, 300.2]
    sent = "".join(f"size({json.dumps(h)});" for h in heights)
    page.goto(place.show("size", view(SIZE + sent)))
    page.wait_for_function("document.querySelector('iframe').style.height === '301px'")
    page.close()


# The server of the second origin ------------------------------------------------------------------------------


def test_the_second_origin_has_one_page(place: Place) -> None:
    import httpx2

    url = place.sandbox.url(place.origin, Domains(connect=("https://api.example.com",)))
    good = httpx2.get(url)
    assert good.status_code == 200
    assert f"frame-ancestors {place.origin}" in good.headers["content-security-policy"]
    assert "connect-src https://api.example.com;" in good.headers["content-security-policy"]
    assert good.headers["connection-allowlist"] == '("https://api.example.com");webrtc=block'
    assert "set-cookie" not in good.headers
    base, _, query = url.partition("/?")
    for bad in (
        f"{base}/",
        f"{base}/other?{query}",
        url.replace("api.example.com", "evil.example.com"),
        url.replace("localhost", "evil.example"),
        url[:-1],
        f"{url}0",
        f"{base}/?{query.rpartition('&key=')[0]}",
        url.replace("&key=", "&app=http://evil.example&key="),
    ):
        assert httpx2.get(bad).status_code == 404, bad
    assert httpx2.post(url).status_code == 404
