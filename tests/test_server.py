"""Offline tests: no ElevenLabs key or network needed."""

import asyncio
import json
import os
import shutil
import sys
import uuid

import pytest

from elevenlabs_multi import server as m


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH", path)
    m._subs.clear()
    m._clients.clear()

    def write(**kw):
        data = {"accounts": [], "default": "auto", "output_dir": str(tmp_path / "out")}
        data.update(kw)
        path.write_text(json.dumps(data))
        return path

    return write


def fake_credits(monkeypatch, credits):
    monkeypatch.setattr(
        m, "account_info",
        lambda n, refresh=False: {"account": n, "ok": True, "credits_remaining": credits[n]},
    )


def test_auto_orders_by_credits_left(cfg, monkeypatch):
    cfg(accounts=["a", "b", "c"])
    fake_credits(monkeypatch, {"a": 500, "b": 9000, "c": 3000})
    assert m.candidates("auto", 100) == ["b", "c", "a"]
    assert m.candidates("auto", 4000) == ["b"]


def test_named_account_is_used_as_is(cfg, monkeypatch):
    cfg(accounts=["a", "b"])
    fake_credits(monkeypatch, {"a": 0, "b": 9000})
    assert m.candidates("a", 10**9) == ["a"]
    with pytest.raises(RuntimeError, match="Unknown account"):
        m.candidates("nope")


def test_default_account_applies_when_account_omitted(cfg, monkeypatch):
    cfg(accounts=["a", "b"], default="a")
    fake_credits(monkeypatch, {"a": 1, "b": 9000})
    assert m.candidates(None) == ["a"]
    assert m.candidates("auto")[0] == "b"


def test_no_accounts_message(cfg):
    cfg(accounts=[])
    with pytest.raises(RuntimeError, match="elevenlabs-multi-mcp add"):
        m.candidates(None)


def test_fallback_moves_to_next_account_on_client_error(cfg, monkeypatch):
    from elevenlabs.core.api_error import ApiError

    cfg(accounts=["a", "b", "c"])
    fake_credits(monkeypatch, {"a": 500, "b": 9000, "c": 3000})
    tried = []

    def fn(name):
        tried.append(name)
        if name == "b":
            raise ApiError(status_code=404, body={"detail": {"message": "voice_not_found"}})
        return "audio"

    assert m.run_with_fallback("auto", 10, fn) == ("c", "audio")
    assert tried == ["b", "c"]
    with pytest.raises(RuntimeError, match="voice_not_found"):
        m.run_with_fallback("b", 10, fn)


def test_fallback_stops_on_server_error(cfg, monkeypatch):
    from elevenlabs.core.api_error import ApiError

    cfg(accounts=["a", "b"])
    fake_credits(monkeypatch, {"a": 5, "b": 9})
    tried = []

    def fn(name):
        tried.append(name)
        raise ApiError(status_code=503, body={"detail": "down"})

    with pytest.raises(RuntimeError):
        m.run_with_fallback("auto", 1, fn)
    assert tried == ["b"]


def test_fmt_time_uses_configured_zone(cfg):
    cfg(timezone="Asia/Manila")
    # 2025-12-16 00:00 UTC = Tue Dec 16, 8:00 AM in Manila
    assert m.fmt_time(1765843200) == "Tue Dec 16, 8:00 AM (Asia/Manila)"
    assert m.fmt_time(None) is None


def test_fmt_time_falls_back_to_local_zone(cfg):
    cfg()
    out = m.fmt_time(1765843200)
    assert out and "(" in out and ("AM" in out or "PM" in out)


def test_env_key_fallback(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_KEY_MY_ACCT_2", "sk_test")
    assert m.get_key("my-acct.2") == "sk_test"


def test_windows_config_location(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "IS_WINDOWS", True)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert m.default_config_path() == tmp_path / "elevenlabs-multi" / "config.json"


def test_keyring_path_with_memory_backend(monkeypatch):
    keyring = pytest.importorskip("keyring")
    from keyring.backend import KeyringBackend

    class Memory(KeyringBackend):
        priority = 1
        store = {}

        def get_password(self, s, u):
            return self.store.get((s, u))

        def set_password(self, s, u, p):
            self.store[(s, u)] = p

        def delete_password(self, s, u):
            self.store.pop((s, u), None)

    old = keyring.get_keyring()
    keyring.set_keyring(Memory())
    try:
        monkeypatch.setattr(m, "IS_MAC", False)
        monkeypatch.setattr(m.getpass, "getpass", lambda prompt="": "  sk_mem  ")
        assert m.store_key_interactively("acct") is True
        assert m.get_key("acct") == "sk_mem"
        m.delete_key("acct")
        with pytest.raises(RuntimeError, match="No API key"):
            m.get_key("acct")
    finally:
        keyring.set_keyring(old)


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows Credential Manager")
def test_windows_credential_manager_round_trip(monkeypatch):
    from keyring.backends.Windows import WinVaultKeyring

    name = "ci-" + uuid.uuid4().hex[:8]
    monkeypatch.setattr(m.getpass, "getpass", lambda prompt="": "sk_win_test")
    try:
        assert m.store_key_interactively(name)
        assert m.get_key(name) == "sk_win_test"
        # Read it straight from Windows Credential Manager, bypassing our code.
        assert WinVaultKeyring().get_password(m.KEYCHAIN_SERVICE, name) == "sk_win_test"
    finally:
        m.delete_key(name)
    with pytest.raises(RuntimeError):
        m.get_key(name)


def test_install_skill(monkeypatch, tmp_path):
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: tmp_path))
    m.cli_install_skill()
    text = (tmp_path / ".claude" / "skills" / "elevenlabs-multi" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: elevenlabs-multi")


def test_mcp_server_over_stdio(tmp_path):
    """Start the installed command as a real MCP server and call tools over stdio."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    exe = shutil.which("elevenlabs-multi-mcp")
    assert exe, "elevenlabs-multi-mcp is not on PATH"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"accounts": ["alpha"], "output_dir": str(tmp_path)}))
    env = dict(os.environ, ELEVENLABS_MULTI_CONFIG=str(config))

    async def run():
        params = StdioServerParameters(command=exe, args=[], env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                bad = await s.call_tool("text_to_speech", {"text": "hi", "voice_id": "x", "account": "nope"})
                ok = await s.call_tool("set_default_account", {"account": "alpha"})
                return names, bad, ok

    names, bad, ok = asyncio.run(run())
    assert {"list_accounts", "list_voices", "list_models", "text_to_speech",
            "generate_sound_effect", "speech_to_text", "set_default_account"} <= names
    is_err = getattr(bad, "is_error", None)
    if is_err is None:
        is_err = getattr(bad, "isError")
    assert is_err and "Unknown account 'nope'" in bad.content[0].text
    assert json.loads(config.read_text())["default"] == "alpha"
