"""Client for the gateway: auth headers, cached MCP session, JSON-RPC and REST calls."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = os.environ.get("MCPGW_URL", "https://mcp.notpa.id/mcp/")
TOKEN_FILE = Path(os.environ.get("MCPGW_TOKEN_FILE", "~/.config/mcp-gateway/tokens/svc-t3.env")).expanduser()
PROFILE = os.environ.get("MCPGW_PROFILE", "t3")
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "mcpgw"
SESSION_FILE = CACHE_DIR / f"session-{PROFILE}"
PROTOCOL = "2025-06-18"
TIMEOUT = float(os.environ.get("MCPGW_TIMEOUT", "120"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib resends every header on a redirect, which would hand the service token to another host."""

    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def rest(path: str):
    """GET a read-only LiteLLM REST listing (same key and permissions as /mcp)."""
    h = base_headers()
    req = urllib.request.Request(urllib.parse.urljoin(URL, path), headers=h)
    try:
        return json.load(OPENER.open(req, timeout=TIMEOUT))
    except urllib.error.HTTPError as e:
        sys.exit(f"mcpgw: HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as e:
        sys.exit(f"mcpgw: cannot reach gateway: {e.reason}")


class SessionGone(Exception):
    pass


def base_headers() -> dict:
    env = {}
    for line in TOKEN_FILE.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    h = {
        "CF-Access-Client-Id": env["CF_ACCESS_CLIENT_ID"],
        "CF-Access-Client-Secret": env["CF_ACCESS_CLIENT_SECRET"],
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
        "User-Agent": "mcpgw/2",
    }
    if PROFILE and PROFILE != "edge":
        h["X-Gateway-Profile"] = PROFILE
    return h


def post(payload: dict, session: str | None, want_id=None):
    """POST one JSON-RPC message. Returns (response dict or None, session id header)."""
    h = base_headers()
    if session:
        h["Mcp-Session-Id"] = session
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers=h, method="POST")
    try:
        resp = OPENER.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        # MCP: 404 on a request with a session id means the session is gone and nothing ran.
        if session and (e.code == 404 or (e.code == 400 and "session" in body.lower())):
            raise SessionGone() from e
        sys.exit(f"mcpgw: HTTP {e.code}: {body}")
    except urllib.error.URLError as e:
        sys.exit(f"mcpgw: cannot reach gateway: {e.reason}")
    sid = resp.headers.get("Mcp-Session-Id") or session
    if want_id is None:
        resp.read()
        return None, sid
    with resp:
        return read_message(resp, want_id), sid


def read_message(resp, want_id):
    """Read through the matching SSE event without waiting for the stream to close."""
    ctype = resp.headers.get("Content-Type", "")
    if "text/event-stream" in ctype:
        data = []
        for raw in resp:
            line = raw.decode(errors="replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line == "" and data:
                msg = json.loads("\n".join(data))
                data = []
                if msg.get("id") == want_id:
                    return msg
        sys.exit("mcpgw: stream ended without a response")
    return json.loads(resp.read() or b"{}")


def new_session() -> str:
    msg, sid = post(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "mcpgw", "version": "2"},
            },
        },
        None,
        0,
    )
    if not sid or "error" in (msg or {}):
        sys.exit(f"mcpgw: initialize failed: {msg}")
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(SESSION_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(sid)
    return sid


def rpc(method: str, params: dict) -> dict:
    sid = SESSION_FILE.read_text().strip() if SESSION_FILE.exists() else None
    for attempt in range(2):
        if not sid:
            sid = new_session()
        try:
            msg, _ = post({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, sid, 1)
        except SessionGone:
            sid = None
            continue
        err = msg.get("error")
        if err:
            sys.exit(f"mcpgw: {err.get('message', err)}")
        result = msg["result"]
        if (
            attempt == 0
            and params.get("name") == "mcp_tool_call"
            and result.get("isError")
            and text_of(result) == "MCPError: Session not found"
        ):
            SESSION_FILE.unlink(missing_ok=True)
            sid = None
            continue
        return result
    sys.exit("mcpgw: could not establish a session")


def text_of(result: dict) -> str:
    out = []
    for c in result.get("content", []):
        out.append(c["text"] if c.get("type") == "text" else f"[{c.get('type')}: {c.get('mimeType', '')}]")
    return "\n".join(out)
