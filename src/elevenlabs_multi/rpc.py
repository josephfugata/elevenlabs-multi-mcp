"""A minimal MCP server over stdio (JSON-RPC 2.0, one message per line), standard library only.

It implements what a tools-only server needs: initialize, ping, tools/list, tools/call.
Each tools/call runs in its own thread, so a long generation doesn't block pings.
When the client closes stdin (the Claude session ends), the process exits.
"""

from __future__ import annotations

import json
import sys
import threading
import traceback

from . import tools
from .server import __version__, short_error

# Versions this server is known to work with. A client asking for another version gets the
# newest one here, and decides itself whether to continue (as the MCP spec describes).
KNOWN_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

_write_lock = threading.Lock()


def _send(msg: dict) -> None:
    line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    with _write_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _reply(mid, result=None, error=None) -> None:
    msg = {"jsonrpc": "2.0", "id": mid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    _send(msg)


def _run_tool(mid, params: dict) -> None:
    name = params.get("name")
    try:
        result = tools.call(name, params.get("arguments"))
        text = json.dumps(result, ensure_ascii=False, indent=1)
        _reply(mid, {"content": [{"type": "text", "text": text}], "isError": False})
    except Exception as e:
        if not isinstance(e, RuntimeError) and getattr(e, "status_code", None) is None:
            traceback.print_exc(file=sys.stderr)
        _reply(mid, {"content": [{"type": "text", "text": short_error(e)}], "isError": True})


def handle(msg: dict) -> None:
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None or mid is None:
        return  # a response, or a notification (initialized, cancelled, ...): nothing to answer
    if method == "initialize":
        asked = params.get("protocolVersion")
        _reply(mid, {
            "protocolVersion": asked if asked in KNOWN_VERSIONS else KNOWN_VERSIONS[-1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "elevenlabs-multi", "version": __version__},
            "instructions": tools.INSTRUCTIONS,
        })
    elif method == "ping":
        _reply(mid, {})
    elif method == "tools/list":
        _reply(mid, {"tools": tools.tool_list()})
    elif method == "tools/call":
        threading.Thread(target=_run_tool, args=(mid, params), daemon=True).start()
    elif method in ("resources/list", "resources/templates/list", "prompts/list"):
        _reply(mid, {method.split("/")[0] if method != "resources/templates/list" else "resourceTemplates": []})
    else:
        _reply(mid, error={"code": -32601, "message": f"Method not found: {method}"})


def serve() -> None:
    stdin = sys.stdin.buffer
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        for m in msg if isinstance(msg, list) else [msg]:
            if isinstance(m, dict):
                try:
                    handle(m)
                except Exception as e:  # never let one bad message kill the server
                    if m.get("id") is not None:
                        _reply(m["id"], error={"code": -32603, "message": str(e)})
