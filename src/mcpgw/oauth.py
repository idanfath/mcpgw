"""Probe an MCP URL, and log in to it with OAuth (discovery, registration, PKCE, loopback callback)."""

import base64
import hashlib
import ipaddress
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlsplit

from . import gateway
from .login import REDIRECT

PORT = 33418
LOGIN_TIMEOUT = 300


def validate_url(url, *, secure=False):
    u = urlsplit(url)
    if not u.hostname or u.username is not None or u.fragment or u.scheme not in ("http", "https"):
        sys.exit("mcpgw: expected an HTTP(S) URL without user info or fragment")
    if secure and u.scheme != "https":
        sys.exit("mcpgw: refusing a non-HTTPS OAuth endpoint or redirect")


def is_loopback(url):
    return urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def check_key_target(asked, final):
    """An API key goes only to the host the user typed, and over plain HTTP only inside the LAN."""
    if urlsplit(final).hostname != urlsplit(asked).hostname:
        sys.exit(f"mcpgw: {asked} redirects to another host. If you trust it with the key, add {final} directly")
    if urlsplit(final).scheme == "https" or is_loopback(final):
        return
    try:
        local = ipaddress.ip_address(urlsplit(final).hostname).is_private
    except ValueError:
        local = False
    if not local:
        sys.exit("mcpgw: refusing to send an API key over plain HTTP outside the local network")


def http(url, data=None, headers=None):
    """No gateway headers or automatic redirects on upstream requests."""
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "mcpgw/2", **(headers or {})})
    try:
        return gateway.OPENER.open(req, timeout=30)
    except urllib.error.HTTPError as e:
        return e
    except (urllib.error.URLError, TimeoutError) as e:
        sys.exit(f"mcpgw: cannot reach upstream: {getattr(e, 'reason', e)}")


def reason(data):
    """The provider's own OAuth error text. Never the rest of the response, which may hold secrets."""
    data = data if isinstance(data, dict) else {}
    text = ": ".join(str(data[k]) for k in ("error", "error_description") if data.get(k))
    return f": {text[:300]}" if text else ""


def _error(resp):
    try:
        return f"HTTP {resp.code}{reason(json.load(resp))}"
    except ValueError:
        return f"HTTP {resp.code}"


def open_quietly(url):
    """webbrowser.open lets Chromium print its internal errors into the terminal."""
    quiet = subprocess.DEVNULL
    try:
        subprocess.Popen(["xdg-open", url], stdin=quiet, stdout=quiet, stderr=quiet, start_new_session=True)
    except OSError:
        pass  # the link is printed as well


def _rpc(url, method, params, msg_id, session=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": gateway.PROTOCOL,
    }
    if session:
        h["Mcp-Session-Id"] = session
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if msg_id is not None:
        body["id"] = msg_id
    return http(url, json.dumps(body).encode(), h)


def probe(url):
    """Return final URL, auth requirement, challenge and suggested description."""
    validate_url(url)
    init = {"protocolVersion": gateway.PROTOCOL, "capabilities": {}, "clientInfo": {"name": "mcpgw", "version": "2"}}
    for _ in range(6):
        if is_loopback(url):
            return url, "none", "", ""
        with _rpc(url, "initialize", init, 0) as resp:
            if resp.code in (307, 308) and resp.headers.get("Location"):
                target = urljoin(url, resp.headers["Location"])
                validate_url(target, secure=urlsplit(url).scheme == "https")
                if is_loopback(target):
                    sys.exit("mcpgw: refusing a redirect to the gateway host itself")
                url = target
                continue
            if resp.code == 401:
                return url, "auth", resp.headers.get("WWW-Authenticate", ""), ""
            msg = gateway.read_message(resp, 0) if resp.code == 200 else {}
            if "result" not in msg:
                sys.exit(f"mcpgw: expected a streamable HTTP MCP endpoint (HTTP {resp.code})")
            name = msg["result"].get("serverInfo", {}).get("name", "")
            sid = resp.headers.get("Mcp-Session-Id")
            break
    else:
        sys.exit("mcpgw: too many redirects")
    # Some servers only challenge after initialization.
    for method, msg_id in (("notifications/initialized", None), ("tools/list", 1)):
        with _rpc(url, method, {}, msg_id, sid) as resp:
            if resp.code == 401:
                return url, "auth", resp.headers.get("WWW-Authenticate", ""), name
            if not 200 <= resp.code < 300:
                sys.exit(f"mcpgw: {method} failed (HTTP {resp.code})")
    return url, "none", "", name


def _get_json(url):
    validate_url(url, secure=True)
    with http(url, headers={"Accept": "application/json"}) as resp:
        if resp.code != 200:
            return None
        try:
            data = json.load(resp)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None


def _well_known(url, name):
    """Metadata URLs to try: path-specific first, then the host root."""
    u = urlsplit(url)
    root, path = f"{u.scheme}://{u.netloc}", u.path.rstrip("/")
    return list(dict.fromkeys([f"{root}/.well-known/{name}{path}", f"{root}/.well-known/{name}"]))


def discover(url, challenge=""):
    """Find the authorization server of an MCP URL. Returns its metadata plus 'resource' and 'scope'."""
    hint = re.search(r'resource_metadata="([^"]+)"', challenge)
    candidates = ([hint[1]] if hint else []) + _well_known(url, "oauth-protected-resource")
    res = next((m for m in map(_get_json, candidates) if m), {})
    resource = res.get("resource") or url
    validate_url(resource, secure=True)
    if urlsplit(resource).netloc != urlsplit(url).netloc:
        sys.exit(f"mcpgw: {url} asks for a token for another host ({resource}); refusing")
    u = urlsplit(url)
    issuer = (res.get("authorization_servers") or [f"{u.scheme}://{u.netloc}"])[0]
    validate_url(issuer, secure=True)
    urls = _well_known(issuer, "oauth-authorization-server") + _well_known(issuer, "openid-configuration")
    urls.append(issuer.rstrip("/") + "/.well-known/openid-configuration")
    meta = next((m for m in map(_get_json, urls) if m and m.get("token_endpoint")), None)
    if not meta:
        sys.exit("mcpgw: the server wants a login but has no OAuth metadata. If it takes an API key, use --bearer.")
    if meta.get("issuer") != issuer or not meta.get("authorization_endpoint"):
        sys.exit("mcpgw: mismatched OAuth issuer or missing authorization endpoint")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        if key in meta:
            validate_url(meta[key], secure=True)
    asked = re.search(r'\bscope="([^"]+)"', challenge)
    scopes = asked[1].split() if asked else list(res.get("scopes_supported") or [])
    if "offline_access" in (meta.get("scopes_supported") or []) and "offline_access" not in scopes:
        scopes.append("offline_access")  # without it some providers give no refresh token
    return {**meta, "resource": resource, "scope": " ".join(scopes)}


def register(meta):
    """Register a client for the loopback redirect. Returns (client_id, client_secret or None, auth method)."""
    if not meta.get("registration_endpoint"):
        sys.exit(
            "mcpgw: this provider has no automatic client registration. "
            f"Create an OAuth app there with redirect {REDIRECT} and pass --client-id."
        )
    offered = meta.get("token_endpoint_auth_methods_supported") or ["none"]
    method = next((m for m in ("none", "client_secret_post", "client_secret_basic") if m in offered), "none")
    body = {
        "client_name": "mcpgw",
        "redirect_uris": [REDIRECT],
        "response_types": ["code"],
        "grant_types": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_method": method,
    }
    if meta["scope"]:
        body["scope"] = meta["scope"]
    with http(
        meta["registration_endpoint"],
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "Accept": "application/json"},
    ) as resp:
        if resp.code not in (200, 201):
            sys.exit(f"mcpgw: client registration refused ({_error(resp)})")
        client = json.load(resp)
    if not isinstance(client, dict) or not client.get("client_id"):
        sys.exit("mcpgw: registration returned no client ID")
    method = client.get("token_endpoint_auth_method", method)
    if method == "none":
        return client["client_id"], None, method
    if method not in ("client_secret_basic", "client_secret_post") or not client.get("client_secret"):
        sys.exit("mcpgw: unsupported client authentication or missing client secret")
    return client["client_id"], client["client_secret"], method


def authorize(meta, client_id, open_browser=True):
    """Run the consent page and return (code, verifier)."""
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    q = {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": meta["resource"],
    }
    if meta["scope"]:
        q["scope"] = meta["scope"]
    sep = "&" if urlsplit(meta["authorization_endpoint"]).query else "?"
    url = meta["authorization_endpoint"] + sep + urlencode(q)
    got = {}
    # RFC 9207: a server that promises `iss` must send it, or the answer may come from another server.
    default_iss = [] if meta.get("authorization_response_iss_parameter_supported") else [meta["issuer"]]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            p = parse_qs(u.query, keep_blank_values=True)
            ok = u.path == "/callback" and p.get("state") == [state] and p.get("iss", default_iss) == [meta["issuer"]]
            if ok:
                got.update({k: v[0] for k, v in p.items()})
            self.send_response(200 if ok else 400)
            self.end_headers()
            self.wfile.write(b"Done. Back to the terminal." if ok else b"Ignored: not this login.")

        def log_message(self, *a):
            pass

    with HTTPServer(("127.0.0.1", PORT), Handler) as srv:
        hosts = [urlsplit(meta[k]).hostname for k in ("authorization_endpoint", "token_endpoint") if meta.get(k)]
        print(f"Login for {meta['resource']} goes through {' and '.join(dict.fromkeys(hosts))}", file=sys.stderr)
        print(
            ("Approve in the browser. If it did not open:" if open_browser else "Open this link to log in:")
            + f"\n{url}\n",
            file=sys.stderr,
            flush=True,
        )
        if open_browser:
            open_quietly(url)
        end = time.monotonic() + LOGIN_TIMEOUT
        while not got and time.monotonic() < end:
            srv.timeout = max(0.1, end - time.monotonic())
            srv.handle_request()
    if not got.get("code") or "error" in got:
        sys.exit(f"mcpgw: login refused{reason(got)}" if got else "mcpgw: no login within 5 minutes")
    return got["code"], verifier


def exchange(meta, client_id, secret, method, code, verifier):
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": meta["resource"],
    }
    h = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    if secret and method == "client_secret_basic":
        h["Authorization"] = (
            "Basic " + base64.b64encode(f"{quote_plus(client_id)}:{quote_plus(secret)}".encode()).decode()
        )
    elif secret:
        form["client_secret"] = secret
    with http(meta["token_endpoint"], urlencode(form).encode(), h) as resp:
        if resp.code != 200:
            sys.exit(f"mcpgw: token exchange failed ({_error(resp)})")
        token = json.load(resp)
    if not isinstance(token, dict) or not isinstance(token.get("access_token"), str) or not token["access_token"]:
        sys.exit("mcpgw: token exchange returned no access token")
    # Validate before creating a server or rotating an existing client.
    body = {k: token[k] for k in ("access_token", "refresh_token") if token.get(k)}
    try:
        if token.get("expires_in") is not None:
            body["expires_in"] = int(token["expires_in"])
        if token.get("scope"):
            body["scopes"] = token["scope"].split()
    except (ValueError, TypeError, AttributeError):
        sys.exit("mcpgw: invalid token lifetime or scope")
    return body


def login(url, challenge="", client_id=None, secret=None, open_browser=True):
    """Full login. Returns (LiteLLM server fields, token response). Saves nothing."""
    meta = discover(url, challenge)
    if client_id:
        methods = meta.get("token_endpoint_auth_methods_supported") or []
        method = "client_secret_basic" if "client_secret_basic" in methods else "client_secret_post"
    else:
        client_id, secret, method = register(meta)
    code, verifier = authorize(meta, client_id, open_browser)
    token = exchange(meta, client_id, secret, method, code, verifier)
    creds = {"client_id": client_id}
    if secret:
        creds |= {"client_secret": secret, "token_endpoint_auth_method": method}
    if meta["scope"]:
        creds["scopes"] = meta["scope"].split()
    fields = {
        "auth_type": "oauth2",
        "oauth2_flow": "authorization_code",
        "credentials": creds,
        "authorization_url": meta["authorization_endpoint"],
        "token_url": meta["token_endpoint"],
    }
    fields["issuer"] = meta["issuer"]
    return fields, token
