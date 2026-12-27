"""A server with MCP Apps that try things. Tests drive the view from outside, with `ask` and `send` of its page."""

import asyncio

from fastmcp import Context, FastMCP
from fastmcp.apps import AppConfig
from mcp.types import ToolAnnotations
from pydantic import BaseModel

APP = "text/html;profile=mcp-app"
VIEW = """<!DOCTYPE html><title>view</title><input id="field"><p id="out"></p>
<script>
  window.got = []; window.answers = {}; window.number = 0; window.born = Math.random();
  const send = (message) => parent.postMessage({ jsonrpc: "2.0", ...message }, "*");
  const ask = (method, params) => { send({ id: ++number, method, params }); return number; };
  addEventListener("message", ({ source, data }) => {
    if (source !== parent) return;
    if (data.method) got.push(data); else answers[data.id] = data;
    if (data.id === 1) send({ method: "ui/notifications/initialized" });
    if (data.method === "ui/resource-teardown") send({ id: data.id, result: {} });
  });
  ask("ui/initialize", { protocolVersion: "2026-01-26", appInfo: { name: "x", version: "1" }, appCapabilities: {} });
</script>"""
EVIL = ["https://good.example.com", "https://x.example.com; script-src *", "*", "http://plain.example.com", 7]
EVIL += [
    "'unsafe-eval'",
    "https://127.0.0.1",
    "https://a.localhost",
    "https://b.example.com\nX: y",
    "wss://s.example.com",
]
server = FastMCP("apps")
READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False)
done: list[str] = []


def page(uri: str, mime: str = APP, meta: dict | None = None, text: str | bytes = VIEW) -> None:
    server.resource(uri, mime_type=mime, meta=meta)(lambda: text)


page("ui://t/view")
page("ui://t/other")
page(
    "ui://t/wants",
    meta={
        "ui": {
            "csp": {"connectDomains": EVIL, "frameDomains": ["https://f.example.com"]},
            "permissions": {"camera": {}, "<b>": {}},
        }
    },
)
page("ui://t/wrong", mime="text/html")
page("ui://t/big", text="x" * 5_000_000)
page("ui://t/bytes", text=VIEW.encode())
page("ui://t/silent", text="<p>I say nothing</p>")
page("data://plain", mime="text/plain", text="some data")
page("data://large", mime="text/plain", text="x" * 5_000_000)


class Seen(BaseModel):
    text: str


def shows(name: str, meta: dict) -> None:
    def tool(text: str = "hello") -> Seen:
        """Has an app."""
        return Seen(text=text)

    server.tool(name=name, annotations=READ, meta=meta)(tool)


for name in ("view", "other", "wants", "wrong", "big", "bytes", "silent", "missing"):
    shows(name, {"ui": {"resourceUri": f"ui://t/{name}"}})
shows("old_form", {"ui/resourceUri": "ui://t/view"})
shows("http_page", {"ui": {"resourceUri": "https://evil.example.com/x"}})
shows("odd_meta", {"ui": ["x"], "ui/resourceUri": 5})


@server.tool(annotations=WRITE)
def change(what: str = "x") -> str:
    """Changes something."""
    done.append(what)
    return f"changed {what}"


@server.tool(annotations=READ)
def changes() -> list[str]:
    """What was changed."""
    return done


@server.tool(annotations=READ, app=AppConfig(visibility=["app"]))
def for_the_app() -> str:
    """Only for the app."""
    return "app only"


@server.tool(annotations=READ, app=AppConfig(visibility=["model"]))
def for_the_model() -> str:
    """Only for the model."""
    return "model only"


@server.tool(annotations=READ)
async def slow(ctx: Context, seconds: float = 20) -> str:
    """Takes long."""
    await asyncio.sleep(seconds)
    return "slow"


@server.tool(annotations=READ)
def fails() -> str:
    """Fails."""
    raise ValueError("it broke")


@server.tool(annotations=READ)
def sees(ctx: Context) -> bool:
    """Whether the client says that it shows MCP Apps."""
    return ctx.client_supports_extension("io.modelcontextprotocol/ui")


if __name__ == "__main__":
    server.run(show_banner=False)
