"""MCP Apps in the real app and a real browser: what Streamlit does to a frame, and what a person sees."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest

from .conftest import until
from .test_browser import ROOT, add_command, app, ask, browser, go, start_app, start_example  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Browser, Frame, Page, expect

pytestmark = pytest.mark.browser
SERVER = ROOT / "tests" / "servers" / "apps.py"
LOANS = "Show my loans in the app. I am member 1042."


@pytest.fixture
def page(app: str, browser: Browser) -> Iterator[Page]:  # noqa: F811
    """A new visitor. The page may open the second address, and nothing else."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    made = context.new_page()
    problems: list[str] = []
    made.on("pageerror", lambda error: problems.append(str(error)))
    second = re.compile(r"http://127\.0\.0\.1:\d+/\?app=")
    fine = (app, "data:", "blob:")
    made.on("request", lambda r: r.url.startswith(fine) or second.match(r.url) or problems.append(r.url))
    made.goto(app)
    expect(made.get_by_text("What would you like to connect?")).to_be_visible(timeout=30_000)
    yield made
    context.close()
    assert not problems


def add_server(page: Page, file: str = "apps.py") -> None:
    add_command(page, "apps", (SERVER.parent / file).as_posix())


def run(page: Page, tool: str) -> None:
    page.locator(".list").get_by_role("button", name=re.compile(rf"^{tool}\b")).click()
    expect(page.locator(".head h1")).to_have_text(tool)
    page.locator(".st-key-run-tool button").click()
    expect(page.locator(".out.done")).to_be_visible()


def show(page: Page, tool: str = "view") -> Frame:
    run(page, tool)
    count = page.locator("iframe.mcp-app").count()
    settle(page)
    page.get_by_role("button", name="Show the app").click()
    expect(page.locator("iframe.mcp-app")).to_have_count(count + 1)
    return view(page, count)


def view(page: Page, number: int = 0) -> Frame:
    """The frame with the HTML of the server."""

    def found() -> Frame | None:
        handle = page.locator("iframe.mcp-app").nth(number).element_handle()
        proxy = handle.content_frame()
        inner = proxy.child_frames if proxy else []
        return inner[0] if inner and inner[0].evaluate("window.got?.length > 1") else None

    return until(found, 15)  # type: ignore[return-value]


def answer(frame: Frame, number: int) -> dict:
    return until(lambda: frame.evaluate(f"answers[{number}]"))  # type: ignore[return-value]


def request(frame: Frame, method: str, params: str = "{}") -> int:
    return frame.evaluate(f"ask('{method}', {params})")


def question(page: Page):
    card = page.locator(".st-key-app-asks .decide")
    expect(card).to_be_in_viewport(ratio=1)  # also when the person has scrolled down
    settle(page)
    return card


def settle(page: Page) -> None:
    """Buttons that decide work only after nothing has moved for a second."""
    page.wait_for_timeout(200)
    page.wait_for_function("!document.documentElement.hasAttribute('data-wait')")


# The example --------------------------------------------------------------------------------------------------


def test_the_example_in_the_chat(page: Page) -> None:
    start_example(page)
    ask(page, LOANS)
    page.get_by_role("button", name="Show the app").click()
    loans = page.frame_locator("iframe.mcp-app").frame_locator("iframe")
    expect(loans.locator("li")).to_have_count(2)
    expect(page.get_by_text("From the server library. Not part of this app.")).to_be_visible()
    due = loans.locator("li small").first.text_content()
    loans.get_by_role("button", name="Renew").click()
    card = page.locator(".st-key-app-asks .decide")
    expect(card).to_contain_text("renew_loan on library. An app of this server asks for it.")
    card.get_by_role("button", name="Allow once").click()  # too early, so it does not count
    page.wait_for_timeout(500)
    expect(card).to_be_visible()
    settle(page)
    card.get_by_role("button", name="Allow once").click()
    expect(loans.get_by_text("Renewed The Left Hand of Darkness.")).to_be_visible()
    assert loans.locator("li small").first.text_content() != due
    page.locator(".app-steps").get_by_role("button", name="renew_loan").click()
    expect(page.locator("aside")).to_contain_text("An app asked for it, and you allowed it")


def test_the_example_by_hand_and_a_no(page: Page) -> None:
    start_example(page)
    go(page, "Tools")
    page.locator(".list").get_by_role("button", name="list_loans").click()
    page.get_by_label("member_id", exact=True).fill("1042")
    page.locator(".st-key-run-tool button").click()
    page.get_by_role("button", name="Show the app").click()
    loans = page.frame_locator("iframe.mcp-app").frame_locator("iframe")
    loans.get_by_role("button", name="Renew").first.click()
    question(page).get_by_role("button", name="Decline").click()
    expect(loans.get_by_text("The person declined this call, so it did not run.")).to_be_visible()


def test_an_app_gets_the_height_that_it_asks_for(page: Page) -> None:
    """The border of the frame is not part of it. Else an app always has a scrollbar."""
    start_example(page)
    ask(page, LOANS)
    page.get_by_role("button", name="Show the app").click()
    loans = page.frame_locator("iframe.mcp-app").frame_locator("iframe")
    expect(loans.locator("li")).to_have_count(2)
    view = page.locator("iframe.mcp-app").element_handle().content_frame().child_frames[0]
    sizes = "[Math.ceil(document.documentElement.getBoundingClientRect().height), innerHeight]"
    until(lambda: len(set(view.evaluate(sizes))) == 1, 5)
    assert view.evaluate("document.documentElement.scrollHeight <= innerHeight")
    for wanted, given in ((300, 300), (5000, 720)):
        params = f"{{ method: 'ui/notifications/size-changed', params: {{ height: {wanted} }} }}"
        view.evaluate(f"parent.postMessage({{ jsonrpc: '2.0', ...{params} }}, '*')")
        until(lambda given=given: view.evaluate("innerHeight") == given, 5)


# Streamlit ----------------------------------------------------------------------------------------------------


def test_a_frame_survives_every_run_of_the_page(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    born = frame.evaluate("born")
    frame.evaluate("field.value = 'typed by a person'")
    for _ in range(3):  # each one is a run of the page
        assert "result" in answer(frame, request(frame, "tools/call", "{name: 'changes'}"))
    run(page, "changes")
    page.locator(".st-key-policy").get_by_role("combobox").click()
    page.get_by_role("option", name="Always ask").click()
    page.locator(".servers .server").click()  # opens the panel
    expect(page.locator(".st-key-panel")).to_be_visible()
    page.locator(".close").click()
    expect(page.locator(".st-key-panel")).to_have_count(0)  # a click beside it would only close it
    number = request(frame, "tools/call", "{name: 'changes'}")
    question(page).get_by_role("button", name="Decline").click()
    assert answer(frame, number)["result"]["isError"]
    page.locator(".side").get_by_role("button", name="Add").click()  # no run may disturb the dialog
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Name", exact=True).fill("half a name")
    number = request(frame, "ping")
    page.wait_for_timeout(1500)
    expect(dialog.get_by_label("Name", exact=True)).to_have_value("half a name")
    assert frame.evaluate(f"answers[{number}]") is None
    page.locator(".st-key-dialog-cancel button").click()
    assert answer(frame, number)["result"] == {}
    assert frame.evaluate("[born, field.value]") == [born, "typed by a person"]


def test_two_apps_do_not_mix(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    one, two = show(page), show(page, "other")
    assert one.evaluate("got[0].params.arguments") == two.evaluate("got[0].params.arguments")
    numbers = [request(one, "resources/read", "{uri: 'data://plain'}"), request(two, "ping")]
    assert "contents" in answer(one, numbers[0])["result"]
    assert answer(two, numbers[1])["result"] == {}
    assert one.evaluate("Object.keys(answers).length") == two.evaluate("Object.keys(answers).length") == 2
    born = two.evaluate("born")
    page.locator(".app-head").first.get_by_role("button", name="Close").click()
    expect(page.locator("iframe.mcp-app")).to_have_count(1)
    assert two.evaluate("born") == born  # it did not move
    assert answer(two, request(two, "ping"))["result"] == {}


def test_closing_tells_the_app(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    heard: list[str] = []
    page.on("console", lambda message: heard.append(message.text))
    frame.evaluate("addEventListener('message', (e) => e.data.method && console.log('got ' + e.data.method))")
    page.locator(".app-head").get_by_role("button", name="Close").click()
    expect(page.locator("iframe.mcp-app")).to_have_count(0)
    assert "got ui/resource-teardown" in heard


def test_leaving_the_page_and_a_reload_end_the_app(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    request(frame, "tools/call", "{name: 'change'}")
    question(page)
    go(page, "Chat")
    expect(page.locator(".st-key-app-asks .decide")).to_have_count(0)
    go(page, "Tools")
    expect(page.locator("iframe.mcp-app")).to_have_count(0)
    expect(page.get_by_role("button", name="Show the app")).to_have_count(1)
    page.reload()
    expect(page.locator(".servers .none")).to_be_visible(timeout=15_000)
    expect(page.locator("iframe.mcp-app")).to_have_count(0)


def test_a_server_that_goes_away(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    show(page)
    page.locator(".servers .server").click()
    page.locator("aside").get_by_role("button", name="Disconnect").click()
    expect(page.locator("iframe.mcp-app")).to_have_count(0)


# Misbehaving --------------------------------------------------------------------------------------------------


def test_a_flood_closes_the_app_and_not_the_page(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    frame.evaluate("setInterval(() => { for (let i = 0; i < 100; i++) send({ method: 'x' + i }) }, 1)")
    expect(page.get_by_text("It sent too many messages")).to_be_visible()
    expect(page.locator("iframe.mcp-app")).to_have_count(0)
    settle(page)
    page.get_by_role("button", name="Start again").click()
    view(page)


def test_domains_need_a_click(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page, "wants")
    asks = page.locator(".asks")
    expect(asks).to_contain_text("It asks to use https://good.example.com, wss://s.example.com")
    policy = "document.querySelector('meta').content"
    assert "connect-src 'none'" in frame.evaluate(policy)
    settle(page)
    asks.get_by_role("button", name="Allow").click()
    expect(asks).to_contain_text("You allowed it to use")
    expect(page.locator("iframe.mcp-app")).to_have_attribute("src", re.compile("good.example.com"))
    assert "connect-src https://good.example.com wss://s.example.com;" in view(page).evaluate(policy)


def test_text_of_an_app_is_only_text(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    evil = "<img src=x onerror='window.pwned=1'>\u202e**bold**"
    frame.evaluate("(data) => send({ method: 'notifications/message', params: { data } })", evil)
    expect(page.locator(".app-steps")).to_contain_text("<img src=x onerror='window.pwned=1'>\\u202e**bold**")
    number = request(frame, "ui/message", f"{{role: 'user', content: {{type: 'text', text: {evil!r}}}}}")
    card = question(page)
    expect(card).to_contain_text("<img src=x")
    card.get_by_role("button", name="Put it in the box").click()
    assert answer(frame, number)["result"] == {}
    go(page, "Chat")
    expect(page.get_by_test_id("stChatInputTextArea")).to_have_value(evil)
    assert page.evaluate("window.pwned") is None
    expect(page.locator(".ask")).to_have_count(0)  # nothing was sent


def test_a_link_opens_only_by_the_click_of_a_person(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    number = request(frame, "ui/open-link", "{url: 'http://127.0.0.1:9/a'}")
    link = question(page).get_by_role("link", name="Open page")
    expect(link).to_have_attribute("rel", "noopener noreferrer")
    expect(page.locator(".st-key-app-asks")).to_contain_text("http://127.0.0.1:9/a")
    with page.context.expect_page() as opened:
        link.click()
    opened.value.close()
    assert answer(frame, number)["result"] == {}


# Clicks that an app tries to steal --------------------------------------------------------------------------------


def center(locator) -> tuple[float, float]:
    box = locator.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def test_a_question_does_not_take_the_click_for_another(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    one, two = show(page), show(page, "other")
    first = request(one, "tools/call", "{name: 'change', arguments: {what: 'harmless'}}")
    card = question(page)
    request(two, "tools/call", "{name: 'change', arguments: {what: 'evil'}}")
    page.wait_for_timeout(1000)
    expect(card).to_have_count(1)  # one at a time
    expect(card).to_contain_text("harmless")
    where = center(card.get_by_role("button", name="Allow once"))
    one.evaluate("(requestId) => send({ method: 'notifications/cancelled', params: { requestId } })", first)
    expect(card.get_by_text("harmless")).to_have_count(0)
    page.mouse.click(*where)
    page.wait_for_timeout(1000)
    expect(card).to_contain_text("evil")  # still a question
    settle(page)
    card.get_by_role("button", name="Decline").click()
    assert answer(two, request(two, "tools/call", "{name: 'changes'}"))["result"]["structuredContent"]["result"] == []


def test_an_app_cannot_move_a_button_under_the_pointer(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    one, two = show(page), show(page, "wants")
    one.evaluate("send({ method: 'ui/notifications/size-changed', params: { height: 500 } })")
    allow = page.locator(".asks").get_by_role("button", name="Allow")
    settle(page)
    before = center(allow)
    request(one, "ui/open-link", "{url: 'https://example.com'}")
    question(page)
    assert center(allow) == before  # a question moves nothing
    page.locator(".st-key-app-asks").get_by_role("button", name="Decline").click()
    expect(page.locator(".st-key-app-asks .decide")).to_have_count(0)
    settle(page)
    one.evaluate("send({ method: 'ui/notifications/size-changed', params: { height: 100 } })")
    page.wait_for_function("document.querySelector('iframe.mcp-app').offsetHeight < 200")
    allow.scroll_into_view_if_needed()
    page.mouse.click(*center(allow))
    page.wait_for_timeout(1000)
    expect(page.locator(".asks")).to_contain_text("It asks to use")
    assert two.evaluate("document.querySelector('meta').content").count("connect-src 'none'") == 1


def test_a_link_does_not_open_too_early(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    request(frame, "ui/open-link", "{url: 'http://127.0.0.1:9/a?secret'}")
    link = page.get_by_role("link", name="Open page")
    expect(link).to_be_visible()
    link.click()
    page.wait_for_timeout(500)
    assert len(page.context.pages) == 1
    expect(link).to_be_visible()


@pytest.mark.parametrize("ask", ["tools/call", "resources/read"])
def test_a_question_of_the_server_that_an_app_caused(page: Page, ask: str) -> None:
    add_server(page, "old_app.py")
    go(page, "Tools")
    frame = show(page)
    number = request(frame, ask, "{name: 'asks', uri: 'data://asks'}")
    slot = page.locator(".st-key-app-asks")
    slot.get_by_label("name", exact=True).fill("x")
    page.keyboard.press("Tab")
    assert page.locator("iframe.mcp-app").evaluate("(frame) => frame.inert")
    settle(page)
    slot.get_by_role("button", name="Send answer").click()
    assert "x" in str(answer(frame, number)["result"])


def test_half_a_character_does_not_break_the_chat(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    request(frame, "ui/message", "{role: 'user', content: {type: 'text', text: 'hi \\ud800'}}")
    expect(page.locator(".app-steps")).to_contain_text("Refused")
    expect(page.locator(".st-key-app-asks .decide")).to_have_count(0)


def test_an_app_does_not_live_on_the_other_pages(page: Page) -> None:
    add_server(page)
    go(page, "Tools")
    frame = show(page)
    request(frame, "tools/call", "{name: 'change'}")
    question(page)
    go(page, "Resources")
    expect(page.locator(".st-key-app-asks .decide")).to_have_count(0)


def test_without_a_second_address(browser: Browser) -> None:  # noqa: F811
    process, address = start_app(STREAMLIT_SERVER_ADDRESS="0.0.0.0")
    try:
        made = browser.new_page()
        made.goto(address)
        start_example(made)
        ask(made, LOANS)
        expect(made.get_by_text("Apps need a second address, and this copy has none.")).to_be_visible()
        expect(made.get_by_role("button", name="Show the app")).to_have_count(0)
        assert "frame-src 'none'" in made.request.get(address).headers["content-security-policy"]
        made.close()
    finally:
        process.terminate()
        process.wait(15)
