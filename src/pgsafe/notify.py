import json
import time
from importlib.metadata import version
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import SecretStr

from pgsafe.config import ConfigError

ATTEMPTS = 3
TIMEOUT_SECONDS = 5
MAX_LENGTH = 1900  # Discord rejects messages over 2000 characters

DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}

"""Check a Discord webhook URL. Errors mention its variable's name, never the URL."""
def parse_webhook_url(name: str, value: SecretStr) -> SecretStr:
    url = parse_heartbeat_url(name, value)
    parts = urlsplit(url.get_secret_value())
    if (
        parts.scheme != "https"
        or parts.hostname not in DISCORD_HOSTS
        or not parts.path.startswith("/api/webhooks/")
    ):
        raise ConfigError(f"{name} must be a Discord webhook: https://discord.com/api/webhooks/...")
    return url

"""Check a heartbeat URL. Errors mention its variable's name, never the URL."""
def parse_heartbeat_url(name: str, value: SecretStr) -> SecretStr:
    url = value.get_secret_value().strip()
    try:
        parts = urlsplit(url)
        valid = parts.scheme in {"http", "https"} and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid or not url.isascii() or not url.isprintable() or " " in url:
        raise ConfigError(f"{name} must be a full http:// or https:// URL")
    return SecretStr(url)

"""Post a message to Discord. Returns what went wrong, or None; it never raises."""
def send_failure(webhook: SecretStr, message: str) -> str | None:
    if len(message) > MAX_LENGTH:
        message = message[: MAX_LENGTH - 3] + "..."
    # Error messages must not be able to ping people.
    payload = {"content": message, "allowed_mentions": {"parse": []}}
    return _send(webhook.get_secret_value(), json.dumps(payload).encode())

"""Tell the monitor that all is well. Returns what went wrong, or None; it never raises."""
def send_heartbeat(heartbeat: SecretStr) -> str | None:
    return _send(heartbeat.get_secret_value())

"""GET, or POST if there is a body. Tries again if that might help.
    The URL is a secret, so report only the status or the kind of error.
    """
def _send(url: str, body: bytes | None = None) -> str | None:
    problem = None
    for attempt in range(ATTEMPTS):
        time.sleep(attempt)
        try:
            request = Request(  # noqa: S310 - parse_heartbeat_url only allows http and https
                url,
                data=body,
                headers={
                    "User-Agent": f"pgsafe/{version('pgsafe')}",
                    "Content-Type": "application/json",
                },
            )
            with urlopen(request, timeout=TIMEOUT_SECONDS):  # noqa: S310
                return None
        except HTTPError as error:
            error.close()
            problem = f"HTTP {error.code}"
            if error.code < 500 and error.code not in {408, 429}:
                break
        except URLError as error:
            problem = type(error.reason).__name__
        except Exception as error:
            problem = type(error).__name__
    return problem