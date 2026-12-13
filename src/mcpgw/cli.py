"""mcpgw: CLI for the self-hosted MCP gateway (LiteLLM behind https://mcp.notpa.id).

  mcpgw search "<what you need>" [-k N] [--schema]   find tools (best matches first)
  mcpgw tools <server> [--schema]                     list all of one server's tools
  mcpgw servers                                       list servers you can reach
  mcpgw call <tool> ['<json args>' | -]               run a tool; args from stdin with -
  mcpgw add <name> <url> [-d DESC] [--bearer]         add and verify a server
  mcpgw login <name>                                  renew an OAuth login
  mcpgw rm <name> [--yes]                             remove a server and its login
  mcpgw check                                         check all visible servers
  mcpgw reset                                         forget the cached session

Auth: Cloudflare Access service token from ~/.config/mcp-gateway/tokens/svc-t3.env
(MCPGW_TOKEN_FILE overrides). Sends X-Gateway-Profile: t3 by default (hides t3_code);
MCPGW_PROFILE=edge shows everything. The MCP session id is cached in ~/.cache/mcpgw/
and reused, so the gateway's per-session tool cache stays warm between commands.
Stdlib only: no dependencies.
"""

import argparse
import json
import sys
import urllib.parse

from . import gateway


def search(query: str, k: int) -> list:
    res = gateway.rpc("tools/call", {"name": "mcp_tool_search", "arguments": {"query": query, "top_k": k}})
    if res.get("isError"):
        sys.exit(f"mcpgw: search failed: {gateway.text_of(res)}")
    data = json.loads(gateway.text_of(res) or "[]")
    return data if isinstance(data, list) else data.get("tools", [])


def params_summary(schema: dict) -> str:
    props = (schema or {}).get("properties", {})
    req = set((schema or {}).get("required", []))
    out = []
    for name, p in props.items():
        typ = (
            p.get("type")
            or "/".join(x.get("type", "?") for x in p.get("anyOf", []) if x.get("type") != "null")
            or "any"
        )
        out.append(f"{name}{'' if name in req else '?'}:{typ}")
    return ", ".join(out)


def show(tools: list, schema: bool) -> None:
    for t in tools:
        desc = " ".join((t.get("description") or "").split())
        print(f"{t['name']}({params_summary(t.get('inputSchema'))})")
        print(f"    {desc[:200]}")
        if schema:
            print("    schema: " + json.dumps(t.get("inputSchema"), ensure_ascii=False))


def main() -> None:
    try:
        run()
    except json.JSONDecodeError:
        sys.exit("mcpgw: invalid JSON response")
    except TimeoutError:
        sys.exit(
            f"mcpgw: no answer after {gateway.TIMEOUT:g} s. After a gateway restart the first search is slow; try again."
        )


def run() -> None:
    ap = argparse.ArgumentParser(
        prog="mcpgw", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=8)
    p.add_argument("--schema", action="store_true")
    p = sub.add_parser("tools")
    p.add_argument("server")
    p.add_argument("--schema", action="store_true")
    sub.add_parser("servers")
    p = sub.add_parser("call")
    p.add_argument("tool")
    p.add_argument("args", nargs="?", default="{}")
    sub.add_parser("check")
    sub.add_parser("reset")
    for cmd in ("add", "login"):
        p = sub.add_parser(cmd)
        p.add_argument("name")
        if cmd == "add":
            p.add_argument("url")
            p.add_argument("-d", "--description", help="shown to agents when they pick a server")
            p.add_argument("--bearer", action="store_true", help="use an API key (prompted, or one line on stdin)")
        p.add_argument("--no-browser", action="store_true", help="only print the login link, e.g. for a private window")
        p.add_argument("--client-id", help="use your own OAuth app instead of automatic registration")
        p.add_argument("--client-secret", action="store_true", help="prompt for that app's secret")
    p = sub.add_parser("rm")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    a = ap.parse_args()

    if a.cmd in ("add", "login", "rm", "check"):
        from . import admin

        if getattr(a, "client_secret", False) and not a.client_id:
            ap.error("--client-secret requires --client-id")
        if getattr(a, "bearer", False) and a.client_id:
            ap.error("--bearer and --client-id cannot be combined")
        return getattr(admin, a.cmd)(a)

    if a.cmd == "reset":
        gateway.SESSION_FILE.unlink(missing_ok=True)
        print("session cleared")
    elif a.cmd == "search":
        show(search(a.query, a.k), a.schema)
    elif a.cmd == "tools":
        ids = [s["server_id"] for s in gateway.rest("/v1/mcp/server") if s["server_name"] == a.server]
        if not ids:
            sys.exit(f"mcpgw: no server named {a.server!r} (see `mcpgw servers`)")
        tools = gateway.rest("/mcp-rest/tools/list?server_id=" + urllib.parse.quote(ids[0])).get("tools", [])
        for t in tools:  # REST names are bare; mcp_tool_call wants <server>-<tool>
            if not t["name"].startswith(a.server + "-"):
                t["name"] = f"{a.server}-{t['name']}"
        show(sorted(tools, key=lambda t: t["name"]), a.schema)
    elif a.cmd == "servers":
        for s in sorted(gateway.rest("/v1/mcp/server"), key=lambda s: s["server_name"]):
            print(f"{s['server_name']:<16} {s.get('description') or ''}".rstrip())
    elif a.cmd == "call":
        raw = sys.stdin.read() if a.args == "-" else a.args
        try:
            args = json.loads(raw or "{}")
        except json.JSONDecodeError as e:
            sys.exit(f"mcpgw: args must be a JSON object: {e}")
        res = gateway.rpc(
            "tools/call", {"name": "mcp_tool_call", "arguments": {"tool_name": a.tool, "arguments": args}}
        )
        print(gateway.text_of(res))
        sys.exit(1 if res.get("isError") else 0)
