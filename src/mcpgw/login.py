"""Log in to gateway MCP servers whose provider only accepts loopback redirects.

usage: mcpgw-login cartesia|vercel|canva_ajeng [--no-browser] [--dry-run]

--no-browser only prints the link, so you can open it in a private window (another account).

Opens the provider's consent page, catches the code on 127.0.0.1:33418, then has
erik-server exchange it and store the token in LiteLLM (storecred.sh). Client ids
and the Cartesia secret are read on the server; no token touches this laptop.
"""

import base64
import hashlib
import json
import re
import secrets
import subprocess
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

REDIRECT = "http://127.0.0.1:33418/callback"
# Canva now refuses the gateway's own redirect, so both Canva accounts share this loopback client.
CANVA = (
    "_sxx5SO-GY1M1X9I",
    "https://mcp.canva.com/authorize",
    "https://mcp.canva.com/token",
    (
        "profile:read design:meta:read design:content:write design:content:read folder:read folder:write "
        "brandtemplate:content:read brandtemplate:meta:read brandtemplate:content:write comment:write comment:read "
        "asset:read asset:write brandkit:read help:answers:read help:answers:write"
    ),
    "https://mcp.canva.com",
    "https://mcp.canva.com",
)
SERVERS = {  # name: (client_id, authorize, token, scope, resource, issuer)
    "cartesia": (
        "b92642e3-677f-4385-81b8-273a9cb8e878",
        "https://mcp.cartesia.ai/authorize",
        "https://mcp.cartesia.ai/token",
        "mcp",
        "https://mcp.cartesia.ai/mcp",
        "https://mcp.cartesia.ai/",
    ),
    "vercel": (
        "cl_WbdtcToDrMR4ZHvXLGAmbfoYCsQjMeS8",
        "https://vercel.com/oauth/authorize",
        "https://api.vercel.com/login/oauth/token",
        "openid offline_access",
        "https://mcp.vercel.com/",
        "https://vercel.com",
    ),
    "canva_ajeng": CANVA,
}
# Runs on the server: exchange the code, print the token JSON only to storecred.sh.
REMOTE = r"""set -euo pipefail
cd ~/mcp-gateway; umask 077; T=$(mktemp); trap 'rm -f "$T"' EXIT
set -a; . ./.env; set +a
python3 - > "$T" <<'PY'
import json, os, sys, urllib.error, urllib.parse, urllib.request
form = json.loads(@FORM@)
if @NAME@ == "cartesia": form["client_secret"] = os.environ["CARTESIA_CLIENT_SECRET"]
req = urllib.request.Request(@TOKEN@, urllib.parse.urlencode(form).encode(),
    {"Accept": "application/json", "User-Agent": "mcpgw-login/1"})
try: body = json.load(urllib.request.urlopen(req, timeout=40))
except urllib.error.HTTPError as e: sys.exit(f"token exchange failed: {e.code} {e.read(400).decode(errors='replace')}")
if "access_token" not in body: sys.exit("token exchange failed: no access_token")
print(f"got token (refresh_token: {'yes' if body.get('refresh_token') else 'NO'}, expires_in: {body.get('expires_in')})", file=sys.stderr)
json.dump(body, sys.stdout)
PY
./storecred.sh @SHNAME@ < "$T"
"""


def main():
    args = [a for a in sys.argv[1:] if a not in ("--dry-run", "--no-browser")]
    if len(args) != 1 or args[0] not in SERVERS:
        sys.exit(__doc__)
    name = args[0]
    cid, authz, token, scope, resource, issuer = SERVERS[name]
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = (
        authz
        + "?"
        + urlencode(
            {
                "client_id": cid,
                "redirect_uri": REDIRECT,
                "response_type": "code",
                "scope": scope,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource,
            }
        )
    )
    if "--dry-run" in sys.argv:
        return print(url)
    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            ok = u.path == "/callback" and q.get("state") == state and q.get("iss", issuer) == issuer
            if ok:
                got.update(q)
            self.send_response(200 if ok else 400)
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab." if ok else b"Ignored: not this login.")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 33418), Handler)
    print(f"Approve {name} in the browser. If it did not open:\n{url}\n")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    while not got:
        srv.handle_request()
    srv.server_close()
    if "code" not in got:
        sys.exit(f"login refused: {got.get('error')} {got.get('error_description', '')}")
    form = {
        "grant_type": "authorization_code",
        "code": got["code"],
        "redirect_uri": REDIRECT,
        "client_id": cid,
        "code_verifier": verifier,
        "resource": resource,
    }
    subs = {"@FORM@": repr(json.dumps(form)), "@NAME@": repr(name), "@TOKEN@": repr(token), "@SHNAME@": name}
    script = re.sub("@[A-Z]+@", lambda m: subs[m[0]], REMOTE)
    sys.exit(
        subprocess.run(
            ["ssh", "-o", "ControlMaster=no", "ubuntu-home", "bash", "-s"], check=False, input=script, text=True
        ).returncode
    )
