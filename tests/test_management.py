import base64
import hashlib
import io
import json
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from mcpgw import admin, cli, gateway, oauth

ROOT = "https://provider.example"
ISSUER = ROOT + "/tenant"
URL = ROOT + "/mcp"
CHALLENGE = f'Bearer resource_metadata="{ROOT}/resource", scope="read"'


@pytest.fixture
def upstream(monkeypatch):
    """Route the provider's HTTPS URLs to a local HTTP fixture after URL validation."""
    seen = []
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body=None, **headers):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.end_headers()
            if body:
                self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            seen.append((self.path, None))
            if self.path == "/v1/mcp/server":
                return self.reply(200, [{"server_id": n, "server_name": n} for n in ("one", "two")])
            if self.path.startswith("/mcp-rest/tools/list?server_id="):
                if self.path.endswith("two") and self.headers.get("X-Fail"):
                    return self.reply(401)
                return self.reply(200, {"tools": [{}]})
            if self.path == "/resource":
                self.reply(200, {"resource": URL, "authorization_servers": [ISSUER]})
            elif self.path == "/.well-known/oauth-authorization-server/tenant":
                self.reply(
                    200,
                    {
                        "issuer": ISSUER,
                        "authorization_endpoint": ROOT + "/authorize",
                        "token_endpoint": ROOT + "/token",
                        "registration_endpoint": ROOT + "/register",
                        "scopes_supported": ["read", "offline_access"],
                    },
                )
            else:
                self.reply(404)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/token":
                seen.append((self.path, parse_qs(raw.decode())))
                return self.reply(200, {"access_token": "token", "refresh_token": "refresh", "expires_in": 60})
            msg = json.loads(raw)
            seen.append((self.path, msg))
            if self.path == "/register":
                return self.reply(201, {"client_id": "fresh"})
            if self.path in ("/307", "/308"):
                return self.reply(int(self.path[1:]), Location="/open")
            if self.path == "/down":
                return self.reply(307, Location="http://provider.example/open")
            if self.path == "/mcp" or (self.path == "/late" and msg["method"] == "tools/list"):
                return self.reply(401, WWW_Authenticate=CHALLENGE)
            if msg["method"] != "initialize":
                return self.reply(202)
            answer = {"id": 0, "result": {"serverInfo": {"name": "Docs"}}}
            if self.path == "/stream":
                self.reply(200, Content_Type="text/event-stream")
                self.wfile.write(f'data: {{"id":42}}\n\ndata: {json.dumps(answer)}\n\n'.encode())
                if not release.wait(5):
                    seen.append(("stream timeout", None))
            else:
                self.reply(200, answer)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        http = oauth.http

        def local(url, *args, **kwargs):
            assert url.startswith(ROOT + "/")
            return http(url.replace(ROOT, f"http://127.0.0.1:{srv.server_port}"), *args, **kwargs)

        monkeypatch.setattr(oauth, "http", local)
        monkeypatch.setattr(gateway, "URL", f"http://127.0.0.1:{srv.server_port}/")
        yield seen
        release.set()
        srv.shutdown()


def test_probe(upstream):
    for path in ("/open", "/307", "/308", "/stream"):
        final = "/stream" if path == "/stream" else "/open"
        assert oauth.probe(ROOT + path) == (ROOT + final, "none", "", "Docs")
    assert ("stream timeout", None) not in upstream
    for path in ("/mcp", "/late"):
        assert oauth.probe(ROOT + path)[1:3] == ("auth", CHALLENGE)
    with pytest.raises(SystemExit, match="non-HTTPS"):
        oauth.probe(ROOT + "/down")


def test_discovery_registration_exchange(upstream, monkeypatch):
    monkeypatch.setattr(oauth, "authorize", lambda *args: ("code", "verifier"))
    fields, token = oauth.login(URL, CHALLENGE)
    assert [path for path, _ in upstream] == [
        "/resource",
        "/.well-known/oauth-authorization-server/tenant",
        "/register",
        "/token",
    ]
    assert upstream[2][1]["redirect_uris"] == ["http://127.0.0.1:33418/callback"]
    assert upstream[3][1]["code_verifier"] == ["verifier"]
    assert fields["credentials"] == {"client_id": "fresh", "scopes": ["read", "offline_access"]}
    assert token["refresh_token"] == "refresh"


def test_confidential_client(upstream, monkeypatch):
    monkeypatch.setattr(oauth, "authorize", lambda *args: ("code", "verifier"))
    fields, _ = oauth.login(URL, CHALLENGE, "manual", "private")
    assert fields["credentials"]["token_endpoint_auth_method"] == "client_secret_post"
    assert upstream[-1][1]["client_secret"] == ["private"]
    assert all(path != "/register" for path, _ in upstream)


def test_callback(monkeypatch):
    statuses = []

    def browser(url):
        query = parse_qs(urlsplit(url).query)
        state = query["state"][0]

        def send():
            for nonce, issuer in (("wrong", ISSUER), (state, "wrong"), (state, ISSUER)):
                args = urlencode({"state": nonce, "iss": issuer, "code": "abc"})
                try:
                    with urllib.request.urlopen(oauth.REDIRECT + "?" + args, timeout=2) as response:
                        statuses.append(response.status)
                except urllib.error.HTTPError as exc:
                    statuses.append(exc.code)

        worker = threading.Thread(target=send)
        worker.start()
        browser.worker, browser.query = worker, query

    monkeypatch.setattr(oauth, "open_quietly", browser)
    monkeypatch.setattr(oauth, "LOGIN_TIMEOUT", 3)
    code, verifier = oauth.authorize(
        {"authorization_endpoint": ROOT + "/authorize", "issuer": ISSUER, "resource": URL, "scope": ""}, "client"
    )
    browser.worker.join()
    assert statuses == [400, 400, 200]
    assert code == "abc"
    assert browser.query["code_challenge_method"] == ["S256"]
    assert browser.query["code_challenge"] == [
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    ]


@pytest.fixture
def remote(monkeypatch, tmp_path):
    writes = []

    def ssh(script):
        if script == admin.CONFIG_NAMES:
            return ["cartesia", "vercel", "canva_ajeng", "figma"]
        method, path, body = json.loads(base64.b64decode(re.search(r'b64decode\("([^"]+)"', script)[1]))
        if method == "GET":
            return 200, [
                {"server_name": n, "server_id": "id", "auth_type": "oauth2", "url": URL}
                for n in ("existing", "cartesia", "vercel", "canva_ajeng", "figma")
            ]
        writes.append((method, path, body))
        return 200, {"server_id": "id"}

    monkeypatch.setattr(admin, "ssh", ssh)
    monkeypatch.setattr(gateway, "SESSION_FILE", tmp_path / "session")
    monkeypatch.setattr(gateway, "rest", lambda path: {"tools": [{"name": "hello"}]})
    return writes


def run(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["mcpgw", *args])
    cli.main()


def test_login_order_and_failure(upstream, remote, monkeypatch):
    def cancel(*args):
        raise SystemExit("denied")

    monkeypatch.setattr(oauth, "authorize", cancel)
    with pytest.raises(SystemExit, match="denied"):
        run(monkeypatch, "add", "new", URL)
    assert not remote
    monkeypatch.setattr(oauth, "authorize", lambda *args: ("code", "verifier"))
    run(monkeypatch, "login", "existing")
    assert [r[:2] for r in remote] == [("PUT", "/v1/mcp/server"), ("POST", "/v1/mcp/server/id/oauth-user-credential")]
    assert remote[0][2]["credentials"]["client_id"] == "fresh"
    assert remote[1][2]["access_token"] == "token"
    assert [path for path, _ in upstream].count("/register") == 2


def test_add_and_remove(upstream, remote, monkeypatch, capsys):
    run(monkeypatch, "add", "new-server", ROOT + "/307")
    body = remote[0][2]
    assert body["server_name"] == "new_server" and "new_server" in capsys.readouterr().err
    assert body["mcp_access_groups"] == ["base"] and body["url"] == ROOT + "/open"
    monkeypatch.setattr("sys.stdin", io.StringIO("dontprint\n"))
    run(monkeypatch, "add", "local", "http://localhost:4001/mcp", "--bearer")
    assert remote[1][2]["credentials"] == {"auth_value": "dontprint"}
    assert "dontprint" not in str(capsys.readouterr())
    with pytest.raises(SystemExit, match="already exists"):
        run(monkeypatch, "add", "existing", URL)
    with pytest.raises(SystemExit, match="--yes"):
        run(monkeypatch, "rm", "existing")
    run(monkeypatch, "rm", "existing", "--yes")
    assert remote[2:] == [("DELETE", "/v1/mcp/server/id", None)]


def test_config_servers(remote, monkeypatch):
    for name in ("cartesia", "vercel", "canva_ajeng", "figma"):
        with pytest.raises(SystemExit, match="litellm.notpa.id/ui" if name == "figma" else "mcpgw-login " + name):
            run(monkeypatch, "login", name)
        with pytest.raises(SystemExit, match="config.yaml"):
            run(monkeypatch, "rm", name, "--yes")
    assert not remote


@pytest.mark.parametrize("fail", [False, True])
def test_check(upstream, monkeypatch, capsys, fail):
    monkeypatch.setattr(gateway, "base_headers", lambda: {"X-Fail": "yes"} if fail else {})
    monkeypatch.setattr(admin, "ssh", lambda *_: pytest.fail("unexpected SSH"))
    with pytest.raises(SystemExit) as exc:
        run(monkeypatch, "check")
    assert exc.value.code == int(fail)
    output = capsys.readouterr().out
    assert "ok   one" in output
    assert ("FAIL two" in output and "HTTP 401" in output) if fail else "ok   two" in output


def test_provider_errors_are_shown_without_the_rest_of_the_response():
    text = oauth.reason({"error": "invalid_grant", "error_description": "code expired", "access_token": "hidden"})
    assert text == ": invalid_grant: code expired"
    assert oauth.reason(["not", "an", "object"]) == ""


@pytest.mark.parametrize(
    "asked,final,ok",
    [
        ("https://a.example/mcp", "https://a.example/mcp/", True),
        ("http://192.168.18.14:8080/mcp", "http://192.168.18.14:8080/mcp", True),
        ("http://127.0.0.1:8770/mcp", "http://127.0.0.1:8770/mcp", True),
        ("https://a.example/mcp", "https://b.example/mcp", False),
        ("http://a.example/mcp", "http://a.example/mcp", False),
        ("http://8.8.8.8/mcp", "http://8.8.8.8/mcp", False),
    ],
)
def test_api_key_only_goes_to_the_typed_host_and_not_in_cleartext(asked, final, ok):
    if ok:
        oauth.check_key_target(asked, final)
    else:
        with pytest.raises(SystemExit):
            oauth.check_key_target(asked, final)


def test_promised_issuer_is_required(monkeypatch):
    def browser(url):
        state = parse_qs(urlsplit(url).query)["state"][0]
        args = urlencode({"state": state, "code": "abc"})
        threading.Thread(target=lambda: _ignore_http_error(oauth.REDIRECT + "?" + args), daemon=True).start()

    monkeypatch.setattr(oauth, "open_quietly", browser)
    monkeypatch.setattr(oauth, "LOGIN_TIMEOUT", 1)
    meta = {"authorization_endpoint": ROOT + "/authorize", "issuer": ISSUER, "resource": URL, "scope": ""}
    with pytest.raises(SystemExit, match="no login"):
        oauth.authorize({**meta, "authorization_response_iss_parameter_supported": True}, "client")


def _ignore_http_error(url):
    try:
        urllib.request.urlopen(url, timeout=2).close()
    except urllib.error.HTTPError:
        pass
