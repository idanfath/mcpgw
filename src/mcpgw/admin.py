"""Add, log in to, check and remove gateway servers through LiteLLM's admin API.

The admin key stays on the server: each call is a small script sent over SSH stdin.
Servers added here live in LiteLLM's database, so nothing restarts. Servers listed in
the server's config.yaml are read-only for this tool.
"""

import base64
import getpass
import json
import re
import subprocess
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit

from . import gateway, oauth
from .login import SERVERS

SSH_HOST = "ubuntu-home"
GROUP = "base"
# Filter responses on the host. Neither errors nor server records should export secrets.
REMOTE = r"""set -eu
cd ~/mcp-gateway
set -a
. ./.env
set +a
python3 - <<'PY'
import base64, http.client, json, os
method, path, body = json.loads(base64.b64decode("@REQ@"))
conn = http.client.HTTPConnection("127.0.0.1", 4000, timeout=60)
conn.request(method, path, json.dumps(body) if body is not None else None, {
    "Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"], "Content-Type": "application/json"})
resp = conn.getresponse()
result = None
if 200 <= resp.status < 300:
    if method == "GET":
        result = [{k: s.get(k) for k in ("server_id", "server_name", "auth_type", "url")} for s in json.load(resp)]
    elif method == "POST" and path == "/v1/mcp/server":
        result = {"server_id": json.load(resp)["server_id"]}
print(json.dumps([resp.status, result]))
PY
"""
# Use LiteLLM's own YAML parser on the mounted config, including quoted names.
CONFIG_NAMES = """cd ~/mcp-gateway && docker compose exec -T litellm python -c '
import json, yaml
print(json.dumps(list(yaml.safe_load(open("/app/config.yaml"))["mcp_servers"])))
' </dev/null
"""


def ssh(script):
    p = subprocess.run(["ssh", "-T", SSH_HOST, "bash", "-s"], check=False, input=script, text=True, capture_output=True)
    if p.returncode:
        why = f": {p.stderr.strip()[-300:]}" if p.returncode == 255 else ""  # 255 is ssh itself, not our script
        sys.exit(f"mcpgw: admin call over ssh {SSH_HOST} failed (exit {p.returncode}){why}")
    try:
        return json.loads(p.stdout)
    except ValueError:
        sys.exit("mcpgw: invalid admin response")


def api(method, path, body=None):
    req = base64.b64encode(json.dumps([method, path, body]).encode()).decode()
    status, result = ssh(REMOTE.replace("@REQ@", req))
    if not 200 <= status < 300:
        sys.exit(f"mcpgw: LiteLLM refused {method} {path} (HTTP {status})")
    return result


def servers():
    return {s["server_name"]: s for s in api("GET", "/v1/mcp/server")}


def clean_name(name):
    """Tool names are <server>-<tool>, so a server name cannot hold a dash."""
    fixed = name.replace("-", "_")
    if not re.fullmatch(r"[A-Za-z0-9_]+", fixed):
        sys.exit(f"mcpgw: bad name {name!r}: use letters, digits and _")
    return fixed


def read_secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = (getpass.getpass(prompt + ": ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
        except (getpass.GetPassWarning, EOFError):
            sys.exit("mcpgw: cannot read a hidden secret; supply one line on stdin")
    if not value:
        sys.exit(f"mcpgw: empty {prompt}")
    return value


def store_token(server_id, token):
    api("POST", f"/v1/mcp/server/{server_id}/oauth-user-credential", token)
    if not token.get("refresh_token") and token.get("expires_in"):
        print("note: the provider gave no refresh token, so this login will expire", file=sys.stderr)


def tool_count(server_id):
    """(number of tools, error text) as the gateway's normal clients see it."""
    try:
        res = gateway.rest("/mcp-rest/tools/list?server_id=" + quote(server_id))
    except SystemExit as e:
        return 0, str(e).removeprefix("mcpgw: ")
    except (OSError, ValueError) as e:
        return 0, str(e) or type(e).__name__
    if not isinstance(res, dict):
        return 0, "invalid tool listing"
    tools = res.get("tools") or []
    return len(tools), "" if tools else str(res.get("message") or res.get("error") or "no tools")


def report(name, server_id):
    gateway.SESSION_FILE.unlink(missing_ok=True)  # the old session does not know the new tools
    n, err = tool_count(server_id)
    if err:
        sys.exit(f"{name} is saved, but listing its tools failed: {err}")
    print(f"{name}: working, {n} tools")


def add(a):
    name = clean_name(a.name)
    if name != a.name:
        print(f"using the name {name!r} (no dashes: tools are called <server>-<tool>)", file=sys.stderr)
    if name in servers():
        sys.exit(f"mcpgw: {name} already exists (log in again with `mcpgw login {name}`)")
    url, kind, challenge, title = oauth.probe(a.url)
    if url != a.url:
        print(f"using the final URL {url}", file=sys.stderr)
    fields, token = {}, None
    if a.bearer:
        fields = {"auth_type": "bearer_token", "credentials": {"auth_value": read_secret("API key")}}
    elif kind == "auth":
        secret = read_secret("client secret") if a.client_secret else None
        fields, token = oauth.login(url, challenge, a.client_id, secret, not a.no_browser)
    server = api(
        "POST",
        "/v1/mcp/server",
        {
            "server_name": name,
            "url": url,
            "transport": "http",
            "description": a.description or title or name,
            "mcp_access_groups": [GROUP],
            **fields,
        },
    )
    if token:
        store_token(server["server_id"], token)
    report(name, server["server_id"])


def find(name):
    s = servers().get(name)
    if not s:
        sys.exit(f"mcpgw: no server named {name!r} (see `mcpgw servers`)")
    return s


def login(a):
    s = find(a.name)
    if a.name in ssh(CONFIG_NAMES):
        action = f"run `mcpgw-login {a.name}`" if a.name in SERVERS else "authorize at https://litellm.notpa.id/ui/"
        sys.exit(f"mcpgw: {a.name} is defined in config.yaml. Instead, {action}")
    if s.get("auth_type") != "oauth2":
        sys.exit(f"mcpgw: {a.name} does not use an OAuth login")
    url, _, challenge, _ = oauth.probe(s["url"])
    if urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1"):
        sys.exit("mcpgw: gateway-local OAuth requires https://litellm.notpa.id/ui/")
    secret = read_secret("client secret") if a.client_secret else None
    fields, token = oauth.login(url, challenge, a.client_id, secret, not a.no_browser)
    api(
        "PUT",
        "/v1/mcp/server",
        {"server_id": s["server_id"], "url": url, "preserve_explicit_oauth_settings": True, **fields},
    )
    store_token(s["server_id"], token)
    report(a.name, s["server_id"])


def rm(a):
    s = find(a.name)
    if a.name in ssh(CONFIG_NAMES):
        sys.exit(f"mcpgw: {a.name} is defined in ~/mcp-gateway/config.yaml on {SSH_HOST}; remove it there")
    if not a.yes:
        if not sys.stdin.isatty():
            sys.exit("mcpgw: pass --yes to remove without a prompt")
        if input(f"Remove {a.name} and its saved login? [y/N] ").lower() != "y":
            sys.exit("cancelled")
    # LiteLLM deletes per-user credentials and invalidates their caches after deleting the row.
    api("DELETE", f"/v1/mcp/server/{s['server_id']}")
    gateway.SESSION_FILE.unlink(missing_ok=True)
    print(f"removed {a.name}")


def check(a):
    """List every server's tools. Needs no admin access."""
    found = sorted(gateway.rest("/v1/mcp/server"), key=lambda s: s["server_name"])
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda s: tool_count(s["server_id"]), found))
    for s, (n, err) in zip(found, results):
        print(f"{'FAIL' if err else 'ok':<5}{s['server_name']:<20}{err or f'{n} tools'}")
    sys.exit(int(any(err for _, err in results)))
