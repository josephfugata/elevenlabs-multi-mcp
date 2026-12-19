"""Offline tests: no ElevenLabs key or internet needed.

A small local HTTP server stands in for api.elevenlabs.io, and a small API description
stands in for ElevenLabs' openapi.json.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from elevenlabs_multi import server as m
from elevenlabs_multi import spec, tools

# ---------------------------------------------------------------- a tiny API description

SPEC = {
    "openapi": "3.1.0",
    "info": {"version": "1.0"},
    "paths": {
        "/v1/text-to-speech/{voice_id}": {"post": {
            "operationId": "text_to_speech_full", "summary": "Text To Speech", "tags": ["text-to-speech"],
            "parameters": [
                {"name": "voice_id", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "output_format", "in": "query", "schema": {"type": "string"}},
                {"name": "xi-api-key", "in": "header", "schema": {"type": "string"}},
            ],
            "requestBody": {"required": True, "content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/TTSBody"}}}},
            "responses": {"200": {"content": {"audio/mpeg": {}}}},
        }},
        "/v1/speech-to-text": {"post": {
            "operationId": "speech_to_text", "summary": "Speech To Text", "tags": ["speech-to-text"],
            "requestBody": {"content": {"multipart/form-data": {"schema": {
                "type": "object", "required": ["model_id"],
                "properties": {"model_id": {"type": "string"},
                               "file": {"anyOf": [{"type": "string", "format": "binary"}, {"type": "null"}]},
                               "diarize": {"type": "boolean"}}}}}},
            "responses": {"200": {"content": {"application/json": {}}}},
        }},
        "/v1/music": {"post": {
            "operationId": "compose_music", "summary": "Compose Music", "tags": ["music"],
            "requestBody": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {"prompt": {"type": "string"}}}}}},
            "responses": {"200": {"content": {"audio/mpeg": {}}}},
        }},
        "/v1/voices/{voice_id}": {"delete": {
            "operationId": "delete_voice", "summary": "Delete Voice", "tags": ["voices"],
            "parameters": [{"name": "voice_id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"content": {"application/json": {}}}},
        }},
        "/v1/history": {"get": {
            "operationId": "get_speech_history", "summary": "Get Generated Items", "tags": ["history"],
            "parameters": [{"name": "page_size", "in": "query", "schema": {"type": "integer"}}],
            "responses": {"200": {"content": {"application/json": {}}}},
        }},
    },
    "components": {"schemas": {
        "TTSBody": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string", "description": "The text", "example": "hi"},
            "voice_settings": {"anyOf": [{"$ref": "#/components/schemas/VoiceSettings"}, {"type": "null"}]},
            "node": {"$ref": "#/components/schemas/Loop"},
        }},
        "VoiceSettings": {"type": "object", "properties": {"stability": {"type": "number"}}},
        "Loop": {"type": "object", "properties": {"child": {"$ref": "#/components/schemas/Loop"}}},
    }},
}

# ---------------------------------------------------------------- a fake api.elevenlabs.io

CREDITS = {"key-a": 500, "key-b": 9000}


class FakeElevenLabs(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        key = self.headers.get("xi-api-key")
        if self.path == "/openapi.json":
            return self._send(200, json.dumps(SPEC).encode())
        if key not in CREDITS:
            return self._send(401, {"detail": {"status": "invalid_api_key", "message": "Invalid API key"}})
        if self.path == "/v1/user/subscription":
            return self._send(200, {"tier": "creator", "status": "active", "character_count": 0,
                                    "character_limit": CREDITS[key], "next_character_count_reset_unix": 1765843200})
        if self.path.startswith("/v1/history"):
            return self._send(200, {"history": [], "query": self.path})
        self._send(404, {"detail": "not found"})

    def do_POST(self):
        key = self.headers.get("xi-api-key")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.startswith("/v1/text-to-speech/"):
            if "missing" in self.path and key == "key-b":
                return self._send(404, {"detail": {"status": "voice_not_found", "message": "voice_not_found"}})
            if json.loads(body).get("text") == "bad":
                return self._send(422, {"detail": [{"loc": ["body", "text"], "msg": "too bad"}]})
            return self._send(200, b"ID3fake-mp3-from-" + key.encode(), "audio/mpeg")
        if self.path == "/v1/speech-to-text":
            ctype = self.headers.get("Content-Type", "")
            return self._send(200, {"language_code": "en", "text": "hello there",
                                    "words": [{"text": "hello", "speaker_id": "s0"}, {"text": " there", "speaker_id": "s1"}],
                                    "multipart": "multipart/form-data" in ctype,
                                    "got_file": b'filename="clip.wav"' in body and b"RIFFDATA" in body,
                                    "diarize_true": b'name="diarize"\r\n\r\ntrue' in body})
        if self.path == "/v1/music":
            return self._send(200, b"music-bytes", "audio/mpeg")
        self._send(404, {"detail": "not found"})

    def do_DELETE(self):
        self._send(200, {"status": "ok"})


@pytest.fixture(scope="module")
def fake_api():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeElevenLabs)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH", path)
    monkeypatch.setenv("ELEVENLABS_MULTI_CACHE", str(tmp_path / "cache"))
    m._subs.clear()
    m._keys.clear()

    def write(**kw):
        data = {"accounts": [], "default": "auto", "output_dir": str(tmp_path / "out")}
        data.update(kw)
        path.write_text(json.dumps(data))
        return path

    return write


@pytest.fixture
def live(cfg, fake_api, monkeypatch, tmp_path):
    """Two accounts talking to the fake API, with a fresh API description index."""
    monkeypatch.setattr(m, "API_BASE", fake_api)
    monkeypatch.setenv("ELEVENLABS_KEY_A", "key-a")
    monkeypatch.setenv("ELEVENLABS_KEY_B", "key-b")
    cfg(accounts=["a", "b"])
    spec.write_index(json.dumps(SPEC).encode())
    return tmp_path


def fake_credits(monkeypatch, credits):
    monkeypatch.setattr(
        m, "account_info",
        lambda n, refresh=False: {"account": n, "ok": True, "credits_remaining": credits[n]},
    )


# ---------------------------------------------------------------- account choice (unchanged behaviour)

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
    cfg(accounts=["a", "b", "c"])
    fake_credits(monkeypatch, {"a": 500, "b": 9000, "c": 3000})
    tried = []

    def fn(name):
        tried.append(name)
        if name == "b":
            raise m.ApiError(404, {"detail": {"message": "voice_not_found"}})
        return "audio"

    assert m.run_with_fallback("auto", 10, fn) == ("c", "audio")
    assert tried == ["b", "c"]
    with pytest.raises(RuntimeError, match="voice_not_found"):
        m.run_with_fallback("b", 10, fn)


@pytest.mark.parametrize("err", [m.ApiError(503, {"detail": "down"}), m.ApiError(422, {"detail": "bad"}),
                                 m.NetworkError("offline")])
def test_fallback_stops_when_every_account_would_fail_the_same(cfg, monkeypatch, err):
    cfg(accounts=["a", "b"])
    fake_credits(monkeypatch, {"a": 5, "b": 9})
    tried = []

    def fn(name):
        tried.append(name)
        raise err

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


# ---------------------------------------------------------------- API description index

def test_index_resolves_refs_and_drops_the_key_header(cfg):
    spec.write_index(json.dumps(SPEC).encode())
    d = spec.describe("text_to_speech_full")
    assert [p["name"] for p in d["params"]] == ["voice_id", "output_format"]  # xi-api-key is ours
    props = d["body"]["schema"]["properties"]
    assert props["text"] == {"type": "string", "description": "The text"}  # example dropped
    assert props["voice_settings"]["nullable"] and "stability" in props["voice_settings"]["properties"]
    assert "nested schema not expanded" in json.dumps(props["node"])  # recursion is cut, not infinite
    assert spec.describe("POST /v1/speech-to-text")["body"]["file_fields"] == ["file"]


def test_search_ranks_phrase_and_lists_areas(cfg):
    spec.write_index(json.dumps(SPEC).encode())
    assert spec.search("text to speech")["results"][0]["operation"] == "text_to_speech_full"
    assert spec.search("speech to text")["results"][0]["operation"] == "speech_to_text"
    assert spec.search("music")["results"][0]["operation"] == "compose_music"
    assert {"tag": "music", "operations": 1} in spec.search("")["areas"]
    with pytest.raises(RuntimeError, match="Closest matches"):
        spec.find_op("make_music_please")


def test_unchanged_description_keeps_changed_at(cfg):
    raw = json.dumps(SPEC).encode()
    first = spec.write_index(raw)
    time.sleep(1.1)
    again = spec.write_index(raw)
    assert again["changed_at"] == first["changed_at"] and again["fetched_at"] > first["fetched_at"]


def test_refresh_runs_in_a_child_process(cfg, fake_api, monkeypatch):
    monkeypatch.setattr(spec, "SPEC_URL", fake_api + "/openapi.json")
    monkeypatch.setenv("ELEVENLABS_OPENAPI_URL", fake_api + "/openapi.json")
    meta = spec.ensure_fresh()
    assert meta["operations"] == 5 and "warning" not in meta
    # Old copy + no network: keep working, with a warning.
    monkeypatch.setenv("ELEVENLABS_OPENAPI_URL", "http://127.0.0.1:9/openapi.json")
    meta = spec.ensure_fresh(force=True)
    assert "Refresh failed" in meta["warning"]
    assert spec.search("music")["results"]


def test_build_request_routes_params():
    spec_ops = {o["id"]: o for o in spec.build_ops(SPEC)}
    r = tools.build_request(spec_ops["text_to_speech_full"],
                            {"voice_id": "a/b", "output_format": "mp3_22050_32", "text": "hi"})
    assert r == {"path": "/v1/text-to-speech/a%2Fb", "query": {"output_format": "mp3_22050_32"},
                 "json_body": {"text": "hi"}}
    with pytest.raises(RuntimeError, match="Missing required parameter.*voice_id"):
        tools.build_request(spec_ops["text_to_speech_full"], {"text": "hi"})
    with pytest.raises(RuntimeError, match="unknown parameter"):
        tools.build_request(spec_ops["get_speech_history"], {"page_size": 5, "oops": 1})


def test_multipart_streams_files(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"x" * 200_000)
    body, ctype, length = m._multipart([("model_id", "scribe_v2"), ("file", f)])
    data = b"".join(body)
    assert len(data) == length and ctype.startswith("multipart/form-data; boundary=")
    assert b'name="file"; filename="a.wav"' in data
    assert b"Content-Type: audio/x-wav" in data or b"Content-Type: audio/wav" in data  # name differs per OS


# ---------------------------------------------------------------- tools against the fake API

def test_list_accounts_and_tts_rotation(live):
    rows = tools.call("list_accounts", {})
    assert {r["account"]: r["credits_remaining"] for r in rows} == {"a": 500, "b": 9000}
    r = tools.call("text_to_speech", {"text": "hello", "voice_id": "v1", "filename": "x"})
    assert r["account_used"] == "b" and Path(r["file"]).read_bytes() == b"ID3fake-mp3-from-key-b"
    assert r["file"].endswith("x.mp3")
    # The voice isn't on b (most credits): auto falls back to a.
    r = tools.call("text_to_speech", {"text": "hello", "voice_id": "missing"})
    assert r["account_used"] == "a"


def test_validation_error_is_readable_and_not_retried(live):
    with pytest.raises(RuntimeError, match=r"HTTP 422: text: too bad") as e:
        tools.call("text_to_speech", {"text": "bad", "voice_id": "v1"})
    assert "a:" not in str(e.value)  # stopped after the first account


def test_speech_to_text_multipart(live):
    clip = live / "clip.wav"
    clip.write_bytes(b"RIFFDATA")
    r = tools.call("speech_to_text", {"file_path": str(clip), "diarize": True, "save_transcript": True})
    assert r["text"] == "hello there"
    assert r["segments"] == [{"speaker": "s0", "text": "hello"}, {"speaker": "s1", "text": "there"}]
    assert Path(r["file"]).read_text() == "hello there"


def test_call_api_generic(live):
    r = tools.call("call_api", {"operation": "compose_music", "params": {"prompt": "lofi"}, "account": "a"})
    assert r["account_used"] == "a" and Path(r["file"]).read_bytes() == b"music-bytes"
    r = tools.call("call_api", {"operation": "get_speech_history", "params": {"page_size": 2}})
    assert r["result"]["query"] == "/v1/history?page_size=2"
    with pytest.raises(RuntimeError, match="confirm_delete"):
        tools.call("call_api", {"operation": "delete_voice", "params": {"voice_id": "v"}})
    r = tools.call("call_api", {"operation": "delete_voice", "params": {"voice_id": "v"}, "confirm_delete": True})
    assert r["result"] == {"status": "ok"}


def test_tool_argument_checks():
    with pytest.raises(RuntimeError, match="Unknown argument"):
        tools.call("list_accounts", {"bogus": 1})
    with pytest.raises(RuntimeError, match="Missing argument"):
        tools.call("describe_api", {})


# ---------------------------------------------------------------- the real thing over stdio

def test_mcp_server_over_stdio_with_official_client(tmp_path, fake_api):
    """Start the server as Claude Code would and talk to it with the official MCP client."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = tmp_path / "config.json"
    config.write_text(json.dumps({"accounts": ["a"], "output_dir": str(tmp_path)}))
    env = dict(os.environ, ELEVENLABS_MULTI_CONFIG=str(config), ELEVENLABS_MULTI_CACHE=str(tmp_path / "cache"),
               ELEVENLABS_API_BASE=fake_api, ELEVENLABS_OPENAPI_URL=fake_api + "/openapi.json",
               ELEVENLABS_KEY_A="key-a")

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "elevenlabs_multi"], env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                init = await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                bad = await s.call_tool("text_to_speech", {"text": "hi", "voice_id": "x", "account": "nope"})
                found = await s.call_tool("search_api", {"query": "music"})
                tts = await s.call_tool("text_to_speech", {"text": "hi", "voice_id": "x"})
                ok = await s.call_tool("set_default_account", {"account": "a"})
                return init, names, bad, found, tts, ok

    init, names, bad, found, tts, ok = asyncio.run(run())
    assert "search_api" in (init.instructions or "")
    assert {"list_accounts", "list_voices", "list_models", "text_to_speech", "generate_sound_effect",
            "speech_to_text", "set_default_account", "search_api", "describe_api", "call_api"} <= names
    is_err = lambda res: getattr(res, "is_error", getattr(res, "isError", None))
    assert is_err(bad) and "Unknown account 'nope'" in bad.content[0].text
    assert not is_err(found) and json.loads(found.content[0].text)["results"][0]["operation"] == "compose_music"
    assert json.loads(tts.content[0].text)["account_used"] == "a"
    assert json.loads(config.read_text())["default"] == "a"


def test_server_exits_when_client_closes(tmp_path):
    p = subprocess.Popen([sys.executable, "-m", "elevenlabs_multi"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         env=dict(os.environ, ELEVENLABS_MULTI_CONFIG=str(tmp_path / "c.json")))
    out, _ = p.communicate(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n', timeout=20)
    assert p.returncode == 0 and json.loads(out) == {"jsonrpc": "2.0", "id": 1, "result": {}}
