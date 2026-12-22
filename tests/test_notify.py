import json
import socket
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from threading import Thread

import pytest
from pydantic import SecretStr

from pgsafe import notify
from pgsafe.config import ConfigError
from pgsafe.notify import (
    parse_heartbeat_url,
    parse_webhook_url,
    send_failure,
    send_heartbeat,
)

"""A real web server on this machine. It answers with `statuses` in turn, then with 200."""
@dataclass
class WebServer:
    url: SecretStr
    statuses: list[int] = field(default_factory=list)
    requests: list[tuple[str, str, bytes]] = field(default_factory=list)
    user_agent: str = ""

@pytest.fixture
def web_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[WebServer]:
    state = WebServer(SecretStr(""))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state.requests.append((self.command, self.path, body))
            state.user_agent = self.headers["User-Agent"]
            self.send_response(state.statuses.pop(0) if state.statuses else 200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args: object) -> None:
            pass

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with TCPServer(("127.0.0.1", 0), Handler) as server:
        state.url = SecretStr(f"http://127.0.0.1:{server.server_address[1]}/token123")
        Thread(target=server.serve_forever, daemon=True).start()
        yield state
        server.shutdown()

def test_failure_is_posted_and_pings_nobody(web_server: WebServer) -> None:
    assert send_failure(web_server.url, "@everyone") is None

    [(method, path, body)] = web_server.requests
    assert (method, path) == ("POST", "/token123")
    assert json.loads(body) == {"content": "@everyone", "allowed_mentions": {"parse": []}}
    assert web_server.user_agent.startswith("pgsafe/")

def test_long_message_is_cut(web_server: WebServer) -> None:
    assert send_failure(web_server.url, "x" * 5000) is None

    content = json.loads(web_server.requests[0][2])["content"]
    assert len(content) == 1900
    assert content.endswith("...")

def test_heartbeat_is_a_get(web_server: WebServer) -> None:
    assert send_heartbeat(web_server.url) is None

    assert web_server.requests == [("GET", "/token123", b"")]

@pytest.mark.parametrize(
    ("statuses", "attempts", "problem"),
    [
        ([500], 2, None),
        ([429, 503], 3, None),
        ([500, 500, 500], 3, "HTTP 500"),
        ([404], 1, "HTTP 404"),  # trying again would not help
    ],
)
def test_retries(
    web_server: WebServer, statuses: list[int], attempts: int, problem: str | None
) -> None:
    web_server.statuses = statuses

    assert send_heartbeat(web_server.url) == problem
    assert len(web_server.requests) == attempts

def test_unreachable_server_is_reported_without_the_url(web_server: WebServer) -> None:
    problem = send_heartbeat(SecretStr("http://127.0.0.1:1/token123"))

    assert problem == "ConnectionRefusedError"

def test_slow_server_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(notify, "ATTEMPTS", 1)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    # It accepts connections, but nobody ever answers.
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = SecretStr(f"http://127.0.0.1:{server.getsockname()[1]}/")
        assert send_heartbeat(url) == "TimeoutError"

@pytest.mark.parametrize(
    "url",
    [
        "https://discord.com/api/webhooks/1/token123",
        "https://discordapp.com/api/webhooks/1/token123\n",
    ],
)
def test_discord_webhook_is_accepted(url: str) -> None:
    webhook = parse_webhook_url("WEBHOOK_URL", SecretStr(url))

    assert webhook.get_secret_value() == url.strip()

@pytest.mark.parametrize(
    "url",
    [
        "token123",
        "http://discord.com/api/webhooks/1/token123",
        "https://discord.com/channels/1/token123",
        "https://discord.com.evil.example/api/webhooks/1/token123",
        "https://hooks.slack.com/services/token123",
    ],
)
def test_other_webhooks_are_rejected(url: str) -> None:
    with pytest.raises(ConfigError, match="WEBHOOK_URL must be a") as caught:
        parse_webhook_url("WEBHOOK_URL", SecretStr(url))

    assert "token123" not in str(caught.value)

@pytest.mark.parametrize(
    "url", ["token123", "file:///token123", "https://", "https://x.com/a b/token123", "https://[x"]
)
def test_bad_heartbeat_url_is_never_repeated(url: str) -> None:
    with pytest.raises(ConfigError, match="HEARTBEAT_URL must be a full") as caught:
        parse_heartbeat_url("HEARTBEAT_URL", SecretStr(url))

    assert "token123" not in str(caught.value)