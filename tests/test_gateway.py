import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mcpgw import cli, gateway


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A fake gateway that only accepts the session id 'fresh'."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((msg["method"], self.headers.get("Mcp-Session-Id"), dict(self.headers)))
            if msg["method"] != "initialize" and self.headers.get("Mcp-Session-Id") != "fresh":
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Session not found")
                return
            self.send_response(200)
            self.send_header("Mcp-Session-Id", "fresh")
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            answer = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"content": [{"type": "text", "text": "hi"}]}}
            note = {"jsonrpc": "2.0", "method": "notifications/progress"}
            for m in (note, answer):
                self.wfile.write(f"event: message\ndata: {json.dumps(m)}\n\n".encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    token = tmp_path / "token.env"
    token.write_text("# comment\nCF_ACCESS_CLIENT_ID='id'\nCF_ACCESS_CLIENT_SECRET=\"secret\"\n")
    monkeypatch.setattr(gateway, "URL", f"http://127.0.0.1:{srv.server_port}/mcp/")
    monkeypatch.setattr(gateway, "TOKEN_FILE", token)
    monkeypatch.setattr(gateway, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(gateway, "SESSION_FILE", tmp_path / "cache" / "session")
    yield seen
    srv.shutdown()
    srv.server_close()


def test_first_call_opens_and_caches_a_session(server):
    assert gateway.text_of(gateway.rpc("tools/call", {})) == "hi"
    assert [m for m, _, _ in server] == ["initialize", "notifications/initialized", "tools/call"]
    assert gateway.SESSION_FILE.read_text() == "fresh"
    assert gateway.SESSION_FILE.stat().st_mode & 0o777 == 0o600
    headers = server[0][2]
    assert (headers["Cf-Access-Client-Id"], headers["Cf-Access-Client-Secret"]) == ("id", "secret")


def test_expired_session_is_replaced(server):
    gateway.CACHE_DIR.mkdir()
    gateway.SESSION_FILE.write_text("stale")
    assert gateway.text_of(gateway.rpc("tools/call", {})) == "hi"
    assert gateway.SESSION_FILE.read_text() == "fresh"


def test_params_summary_marks_optional_params():
    schema = {
        "properties": {"a": {"type": "string"}, "b": {"anyOf": [{"type": "integer"}, {"type": "null"}]}, "c": {}},
        "required": ["a"],
    }
    assert cli.params_summary(schema) == "a:string, b?:integer, c?:any"


def test_timeout_is_a_message_not_a_traceback(monkeypatch):
    def slow(*a):
        raise TimeoutError

    monkeypatch.setattr(gateway, "rest", slow)
    monkeypatch.setattr("sys.argv", ["mcpgw", "servers"])
    with pytest.raises(SystemExit, match="no answer after"):
        cli.main()


def test_redirects_are_refused_so_the_token_stays_home(server, monkeypatch):
    hits = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(gateway, "URL", f"http://127.0.0.1:{srv.server_port}/mcp/")
    with pytest.raises(SystemExit, match="HTTP 302"):
        gateway.rest("/list")
    with pytest.raises(SystemExit, match="HTTP 302"):
        gateway.rpc("tools/call", {})
    srv.shutdown()
    srv.server_close()
    assert hits == ["/list", "/mcp/"]
