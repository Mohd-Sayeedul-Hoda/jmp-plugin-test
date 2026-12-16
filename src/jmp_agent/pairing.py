"""TYM1 pairing tokens, the trusted-gateway rule, and the on-disk pairing store.

A token is ``TYM1.`` + base64url(JSON{url, token_id, secret, display}), minted by
tymeline-integration-srv (pkg/services/plugintoken). It is not signed: anyone holding
one can rewrite the URL, so ``is_trusted_gateway`` runs before the secret is sent.
Same rules as kicad-plugin so every Tymeline plugin behaves alike.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from jmp_agent import secret_store
from jmp_agent.paths import pairing_path

TOKEN_PREFIX = "TYM1."
CONNECT_PATH = "/api/v1/integrations/plugin/connect"
TRUSTED_GATEWAY_SUFFIXES = ("tymeline.app",)

# The local test backend (autocad-agent-backend, `make run`) and its development secret.
LOCAL_TEST_URL = "ws://127.0.0.1:9800/v1/plugin/connect"
LOCAL_TEST_SECRET = "dev"

UNAUTHORIZED_MESSAGE = (
    "Pairing rejected: the token is invalid, revoked or expired. "
    "Create a new token on the JMP tile in Tymeline and pair again."
)
UNTRUSTED_GATEWAY_MESSAGE = (
    "Refusing to connect: that token points at a host outside Tymeline. "
    "Get a fresh token from Tymeline rather than from anyone else."
)


@dataclass(frozen=True)
class PairingToken:
    url: str
    token_id: str
    secret: str
    display: str = ""

    def safe(self) -> str:
        """Description safe to log: never includes the secret."""
        who = f" as '{self.display}'" if self.display else ""
        return f"token_id={self.token_id} url={self.url}{who}"


def parse_token(raw: str | None) -> PairingToken:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Pairing token is empty.")
    if not text.startswith(TOKEN_PREFIX):
        raise ValueError("Pairing token must start with TYM1. Copy the whole token from Tymeline.")
    try:
        data = json.loads(_b64url_decode(text[len(TOKEN_PREFIX):]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Pairing token is malformed.") from exc
    if not isinstance(data, dict):
        raise ValueError("Pairing token is malformed.")
    tok = PairingToken(
        url=_str(data, "url"),
        token_id=_str(data, "token_id"),
        secret=_str(data, "secret"),
        display=_str(data, "display"),
    )
    if not tok.url or not tok.token_id or not tok.secret:
        raise ValueError("Pairing token is incomplete. Create a new one in Tymeline.")
    return tok


def make_token(url: str, secret: str, token_id: str = "local-test", display: str = "") -> str:
    """Build a TYM1 token by hand, for a test backend that has no token minting.

    The real hub mints tokens on the tool's tile; this is the same encoding, so the
    plugin pairs with a test backend exactly as it would with Tymeline.
    """
    if not url.strip() or not secret.strip() or not token_id.strip():
        raise ValueError("url, secret and token_id are required")
    body = {"url": url.strip(), "token_id": token_id.strip(), "secret": secret.strip(), "display": display}
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def local_test_token(url: str = LOCAL_TEST_URL, secret: str = LOCAL_TEST_SECRET) -> str:
    return make_token(url, secret, token_id="local-test", display="local test backend")


def is_loopback_host(host: str) -> bool:
    name = unquote(host.strip().strip("[]")).rstrip(".").lower()
    if name in {"localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def is_trusted_gateway(url: str | None) -> bool:
    """wss:// to *.tymeline.app, or anything on loopback (local development)."""
    if not url or not url.strip():
        return False
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if scheme not in {"ws", "wss"} or not host:
        return False
    if is_loopback_host(host):
        return True
    if scheme != "wss":
        return False
    name = host.rstrip(".").lower()
    return any(name == s or (name.endswith("." + s) and len(name) > len(s) + 1) for s in TRUSTED_GATEWAY_SUFFIXES)


def save_pairing(token: PairingToken, path: Path | None = None) -> Path:
    """Save the pairing; the secret goes through secret_store (DPAPI on Windows)."""
    dest = path or pairing_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "url": token.url,
        "token_id": token.token_id,
        "display": token.display,
        "secret_protected": secret_store.protect(token.secret),
    }
    dest.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(dest, 0o600)  # owner-only on POSIX; on Windows DPAPI does the protecting
    except OSError:
        pass
    return dest


def load_pairing(path: Path | None = None) -> PairingToken | None:
    """The saved pairing, or None if there is none or its secret cannot be read back.

    A file from an older version keeps the secret in plain text under "secret": it is
    read, then saved again in the protected form.
    """
    dest = path or pairing_path()
    try:
        data = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    legacy = _str(data, "secret")
    secret = secret_store.unprotect(_str(data, "secret_protected")) if "secret_protected" in data else legacy
    tok = PairingToken(_str(data, "url"), _str(data, "token_id"), secret or "", _str(data, "display"))
    if not (tok.url and tok.token_id and tok.secret):
        return None
    if legacy and "secret_protected" not in data:
        try:
            save_pairing(tok, dest)
        except OSError:
            pass
    return tok


def pairing_encrypted(path: Path | None = None) -> bool:
    dest = path or pairing_path()
    try:
        data = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and secret_store.is_encrypted(_str(data, "secret_protected"))


def clear_pairing(path: Path | None = None) -> bool:
    dest = path or pairing_path()
    try:
        dest.unlink()
        return True
    except OSError:
        return False


def _str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _b64url_decode(value: str) -> bytes:
    if not value:
        raise ValueError("empty payload")
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))
