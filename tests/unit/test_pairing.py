import base64
import json
import os
import stat
import sys

import pytest

from jmp_agent import pairing


def make_token(url="wss://staging-new-tools.tymeline.app/api/v1/integrations/plugin/connect",
               token_id="tok-1", secret="s3cret", display="Acme — sam@acme.com"):
    """Mint the way the Go service does: TYM1. + RawURLEncoding (no padding) of JSON."""
    body = json.dumps({"url": url, "token_id": token_id, "secret": secret, "display": display})
    return "TYM1." + base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")


def test_parse_round_trip():
    tok = pairing.parse_token("  " + make_token() + "\n")
    assert tok.token_id == "tok-1"
    assert tok.secret == "s3cret"
    assert tok.display == "Acme — sam@acme.com"
    assert "s3cret" not in tok.safe()


@pytest.mark.parametrize("raw,msg", [
    ("", "empty"),
    ("TYM2.abc", "TYM1"),
    ("TYM1.!!!", "malformed"),
    ("TYM1." + base64.urlsafe_b64encode(b'{"url":"x"}').decode().rstrip("="), "incomplete"),
])
def test_parse_rejects(raw, msg):
    with pytest.raises(ValueError, match=msg):
        pairing.parse_token(raw)


@pytest.mark.parametrize("url,trusted", [
    ("wss://staging-new-tools.tymeline.app/api/v1/integrations/plugin/connect", True),
    ("wss://tymeline.app/x", True),
    ("ws://staging-new-tools.tymeline.app/x", False),  # secret in cleartext
    ("wss://tymeline.app.evil.com/x", False),
    ("wss://eviltymeline.app/x", False),
    ("ws://127.0.0.1:8080/x", True),
    ("ws://localhost:8080/x", True),
    ("ws://[::1]:8080/x", True),
    ("https://tymeline.app/x", False),
    ("", False),
])
def test_trusted_gateway(url, trusted):
    assert pairing.is_trusted_gateway(url) is trusted


def test_store_round_trip(tmp_path):
    path = tmp_path / "pairing.json"
    tok = pairing.parse_token(make_token())
    pairing.save_pairing(tok, path)
    assert pairing.load_pairing(path) == tok
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert pairing.clear_pairing(path)
    assert pairing.load_pairing(path) is None
    assert not pairing.clear_pairing(path)


def test_load_ignores_garbage(tmp_path):
    path = tmp_path / "pairing.json"
    path.write_text("not json")
    assert pairing.load_pairing(path) is None


def test_make_token_round_trips_and_local_test_is_trusted():
    from jmp_agent.pairing import LOCAL_TEST_URL, is_trusted_gateway, local_test_token, make_token, parse_token

    tok = parse_token(make_token("wss://hub.tymeline.app/x", "s3cret", token_id="t-1", display="me"))
    assert (tok.url, tok.token_id, tok.secret, tok.display) == ("wss://hub.tymeline.app/x", "t-1", "s3cret", "me")
    local = parse_token(local_test_token())
    assert local.url == LOCAL_TEST_URL and local.secret == "dev" and is_trusted_gateway(local.url)


def test_saved_secret_is_not_plain_json_field_and_legacy_file_is_upgraded(tmp_path, monkeypatch):
    from jmp_agent import secret_store

    path = tmp_path / "pairing.json"
    tok = pairing.parse_token(make_token())
    pairing.save_pairing(tok, path)
    data = json.loads(path.read_text())
    assert "secret" not in data and data["secret_protected"].startswith(("plain:", "dpapi:"))

    # An older version's file, secret in plain text: loads, then is rewritten protected.
    path.write_text(json.dumps({"url": tok.url, "token_id": tok.token_id, "secret": tok.secret, "display": tok.display}))
    assert pairing.load_pairing(path) == tok
    assert "secret" not in json.loads(path.read_text())

    # Windows: the secret goes through DPAPI; a blob that will not decrypt means no pairing.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(secret_store, "_dpapi_protect", lambda b: b[::-1])
    monkeypatch.setattr(secret_store, "_dpapi_unprotect", lambda b: b[::-1])
    pairing.save_pairing(tok, path)
    assert pairing.pairing_encrypted(path)
    assert tok.secret not in path.read_text()
    assert pairing.load_pairing(path) == tok

    def fail(_):
        raise OSError("other user")

    monkeypatch.setattr(secret_store, "_dpapi_unprotect", fail)
    assert pairing.load_pairing(path) is None
