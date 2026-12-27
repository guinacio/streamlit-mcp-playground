"""A server on an old protocol version with an app, for tests only. The tool and the resource `asks` ask the person.

It speaks JSON-RPC by hand. On such a connection a question does not say what caused it.
"""

import json
import sys

from apps import APP, VIEW

FORM = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
SHAPE = {"type": "object", "properties": {}}
READ = {"readOnlyHint": True}
TOOLS = [
    {"name": "view", "inputSchema": SHAPE, "annotations": READ, "_meta": {"ui": {"resourceUri": "ui://t/view"}}},
    {"name": "asks", "inputSchema": SHAPE, "annotations": READ},
]
waiting: list[tuple[int, str]] = []


def send(message: dict) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def result(method: str, text: str) -> dict:
    if method == "tools/call":
        return {"content": [{"type": "text", "text": text}]}
    return {"contents": [{"uri": "data://asks", "mimeType": "text/plain", "text": text}]}


for line in sys.stdin:
    got = json.loads(line)
    method, number, params = got.get("method"), got.get("id"), got.get("params") or {}
    if method == "initialize":
        info = {"name": "old", "version": "1"}
        can = {"tools": {}, "resources": {}}
        send({"id": number, "result": {"protocolVersion": "2025-06-18", "capabilities": can, "serverInfo": info}})
    elif method == "tools/list":
        send({"id": number, "result": {"tools": TOOLS}})
    elif method in {"resources/list", "resources/templates/list"}:
        send({"id": number, "result": {"resources": [], "resourceTemplates": []}})
    elif params.get("uri") == "ui://t/view":
        page = {"uri": "ui://t/view", "mimeType": APP, "text": VIEW}
        send({"id": number, "result": {"contents": [page]}})
    elif params.get("name") == "view":
        send({"id": number, "result": result(method, "hello")})
    elif method in {"tools/call", "resources/read"}:
        waiting.append((number, method))
        send({"id": "ask", "method": "elicitation/create", "params": {"message": "Who?", "requestedSchema": FORM}})
    elif number == "ask" and waiting:
        number, method = waiting.pop()
        send({"id": number, "result": result(method, json.dumps(got.get("result")))})
    elif method and number is not None:
        send({"id": number, "error": {"code": -32601, "message": "no such method"}})
