"""One MCP server for many ElevenLabs accounts (macOS, Windows, Linux).

Account names live in a small JSON config (names only, never keys):
  macOS / Linux: ~/.config/elevenlabs-multi/config.json
  Windows:       %APPDATA%\\elevenlabs-multi\\config.json
API keys live in the operating system's secret store:
  macOS:   Keychain (service "elevenlabs-multi", account = the name)
  Windows: Credential Manager (same service / name, via the keyring package)
  Linux:   Secret Service / KWallet (via keyring)
Fallback for CI / headless use: environment variable ELEVENLABS_KEY_<NAME>.

Run with no arguments to serve MCP over stdio. Other commands:
  elevenlabs-multi-mcp add <name>        store a key (prompted, hidden) and register the account
  elevenlabs-multi-mcp remove <name>     forget an account and delete its key
  elevenlabs-multi-mcp list              show accounts and their remaining credits
  elevenlabs-multi-mcp default <name|auto>
  elevenlabs-multi-mcp install-skill     copy the Claude Code skill into ~/.claude/skills
"""

from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

KEYCHAIN_SERVICE = "elevenlabs-multi"
IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def default_config_path() -> Path:
    if IS_WINDOWS and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "elevenlabs-multi" / "config.json"
    return Path("~/.config/elevenlabs-multi/config.json").expanduser()


CONFIG_PATH = Path(os.environ["ELEVENLABS_MULTI_CONFIG"]).expanduser() if os.environ.get(
    "ELEVENLABS_MULTI_CONFIG") else default_config_path()
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
CACHE_SECONDS = 60


# ---------------------------------------------------------------- config

def load_config() -> dict:
    cfg = {"accounts": [], "default": "auto", "output_dir": "~/Downloads/ElevenLabs"}
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- secret store

def env_key_name(name: str) -> str:
    return "ELEVENLABS_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _keyring():
    import keyring  # Windows Credential Manager / Linux Secret Service

    return keyring


def get_key(name: str) -> str:
    env = os.environ.get(env_key_name(name))
    if env:
        return env
    key = None
    if IS_MAC:
        # The `security` CLI made these items, so reading them back with it never
        # triggers a Keychain "allow access" dialog.
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
            capture_output=True, text=True,
        )
        key = r.stdout.strip() if r.returncode == 0 else None
    else:
        try:
            key = _keyring().get_password(KEYCHAIN_SERVICE, name)
        except Exception:
            key = None
    if not key:
        raise RuntimeError(
            f"No API key found for account '{name}'. Add it in a terminal with: "
            f"elevenlabs-multi-mcp add {name}"
        )
    return key


def store_key_interactively(name: str) -> bool:
    """Ask for the key with hidden input and save it. The key never appears in argv."""
    if IS_MAC:
        # `-w` as the last option makes `security` prompt for the secret itself.
        r = subprocess.run([
            "security", "add-generic-password", "-U",
            "-s", KEYCHAIN_SERVICE, "-a", name, "-l", f"ElevenLabs ({name})", "-w",
        ])
        return r.returncode == 0
    key = getpass.getpass("API key: ").strip()
    if not key:
        return False
    _keyring().set_password(KEYCHAIN_SERVICE, name, key)
    return True


def delete_key(name: str) -> None:
    if IS_MAC:
        subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name],
                       capture_output=True)
        return
    try:
        _keyring().delete_password(KEYCHAIN_SERVICE, name)
    except Exception:
        pass


# ---------------------------------------------------------------- clients / credits

_clients: dict = {}
_subs: dict = {}  # name -> (fetched_at, info dict)


def client(name: str):
    from elevenlabs.client import ElevenLabs

    if name not in _clients:
        _clients[name] = ElevenLabs(api_key=get_key(name))
    return _clients[name]


def display_tz():
    """Zone for times shown to the user: config "timezone" (e.g. "Asia/Manila"), else the computer's."""
    name = load_config().get("timezone") or os.environ.get("ELEVENLABS_MULTI_TZ")
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name), name
        except Exception:
            pass
    local = datetime.now().astimezone().tzinfo
    return local, None


def fmt_time(unix: int | None) -> str | None:
    if not unix:
        return None
    tz, label = display_tz()
    dt = datetime.fromtimestamp(unix, tz=timezone.utc).astimezone(tz)
    hour = dt.hour % 12 or 12  # no %-d / %-I: they don't exist on Windows
    text = f"{dt:%a %b} {dt.day}, {hour}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"
    return f"{text} ({label or dt.tzname()})"


def account_info(name: str, refresh: bool = False) -> dict:
    cached = _subs.get(name)
    if cached and not refresh and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        s = client(name).user.subscription.get()
        used, limit = s.character_count or 0, s.character_limit or 0
        info = {
            "account": name,
            "ok": True,
            "tier": s.tier,
            "status": s.status,
            "credits_used": used,
            "credits_limit": limit,
            "credits_remaining": max(limit - used, 0),
            "resets": fmt_time(s.next_character_count_reset_unix),
        }
    except Exception as e:  # bad key, network, missing keychain item...
        info = {"account": name, "ok": False, "error": short_error(e), "credits_remaining": -1}
    _subs[name] = (time.time(), info)
    return info


def short_error(e: Exception) -> str:
    body = getattr(e, "body", None)
    status = getattr(e, "status_code", None)
    if body is not None:
        detail = body.get("detail", body) if isinstance(body, dict) else body
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("status") or detail
        return f"HTTP {status}: {detail}"
    return str(e)


def candidates(account: str | None, needed: int = 0) -> list[str]:
    """Accounts to try, in order. None = the configured default. A named account means only that one."""
    cfg = load_config()
    if not account:
        account = cfg.get("default") or "auto"
    if not cfg["accounts"]:
        raise RuntimeError("No accounts set up yet. In a terminal run: elevenlabs-multi-mcp add <name>")
    if account and account != "auto":
        if account not in cfg["accounts"]:
            raise RuntimeError(f"Unknown account '{account}'. Known: {', '.join(cfg['accounts'])}")
        return [account]
    infos = [account_info(n) for n in cfg["accounts"]]
    ok = [i for i in infos if i["ok"]]
    ok.sort(key=lambda i: i["credits_remaining"], reverse=True)
    enough = [i["account"] for i in ok if i["credits_remaining"] >= needed]
    if not enough:
        raise RuntimeError(
            f"No account has {needed} credits left. Status: "
            + json.dumps([{k: i.get(k) for k in ("account", "credits_remaining", "error")} for i in infos])
        )
    return enough


def run_with_fallback(account: str | None, needed: int, fn):
    """Call fn(name) on each candidate account until one works.

    A named account is tried once. In auto mode, a failure such as voice-not-found
    or quota-exceeded moves on to the next account; ElevenLabs only charges for
    successful generations.
    """
    errors = []
    for name in candidates(account, needed):
        try:
            result = fn(name)
            _subs.pop(name, None)  # credits changed
            return name, result
        except Exception as e:
            errors.append(f"{name}: {short_error(e)}")
            status = getattr(e, "status_code", None)
            if status is not None and status >= 500:
                break  # server trouble: don't burn through every account
    raise RuntimeError("All tried accounts failed -> " + " | ".join(errors))


def output_path(prefix: str, filename: str | None, ext: str) -> Path:
    out_dir = Path(load_config()["output_dir"]).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    if filename:
        p = Path(filename).expanduser()
        return p if p.is_absolute() else out_dir / p
    return out_dir / f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{ext}"


def ext_for(output_format: str) -> str:
    return output_format.split("_")[0]


# ---------------------------------------------------------------- MCP tools

def build_server():
    import functools
    import logging

    try:  # mcp 2.x
        from mcp.server.mcpserver import MCPServer as FastMCP
        from mcp.server.mcpserver.exceptions import ToolError
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError

    logging.getLogger("httpx").setLevel(logging.WARNING)

    mcp = FastMCP(
        "elevenlabs-multi",
        instructions=(
            "ElevenLabs across several of the user's accounts. Every tool takes `account`: "
            "a name from list_accounts, or 'auto' to use the account with the most credits left "
            "(falling back to the next one if a generation fails there). Generations spend credits: "
            "never repeat a call just to retry. Cloned/custom voices exist only on the account that "
            "made them, so use list_voices on that account to get voice IDs. Audio files are saved "
            "to disk and the path is returned."
        ),
    )

    def tool():
        """Register a tool whose errors reach Claude as readable messages."""
        def deco(fn):
            @functools.wraps(fn)
            def inner(*args, **kwargs):
                try:
                    return fn(*args, **kwargs)
                except ToolError:
                    raise
                except Exception as e:
                    raise ToolError(short_error(e)) from e
            return mcp.tool()(inner)
        return deco

    @tool()
    def list_accounts(refresh: bool = False) -> list[dict]:
        """List the configured ElevenLabs accounts with tier, credits used/left and next reset time.
        Set refresh=True to bypass the 60-second cache."""
        cfg = load_config()
        rows = [account_info(n, refresh) for n in cfg["accounts"]]
        for r in rows:
            r["is_default"] = r["account"] == cfg.get("default")
        return rows or [{"note": "No accounts yet. Run in a terminal: elevenlabs-multi-mcp add <name>"}]

    @tool()
    def list_voices(account: str, search: str | None = None, limit: int = 30) -> list[dict]:
        """List voices available on one account (premade, cloned, generated, library voices added to it).
        `search` filters by name/description. Use a specific account name, not 'auto'."""
        name = candidates(account)[0]
        resp = client(name).voices.search(search=search, page_size=min(max(limit, 1), 100))
        return [
            {
                "voice_id": v.voice_id,
                "name": v.name,
                "category": v.category,
                "labels": v.labels,
                "description": (v.description or "")[:160] or None,
            }
            for v in resp.voices
        ]

    @tool()
    def list_models(account: str | None = None) -> list[dict]:
        """List text-to-speech models (id, name, languages) available to an account."""
        name = candidates(account)[0]
        return [
            {
                "model_id": m.model_id,
                "name": m.name,
                "can_do_tts": m.can_do_text_to_speech,
                "languages": [l.language_id for l in (m.languages or [])][:40],
            }
            for m in client(name).models.list()
        ]

    @tool()
    def text_to_speech(
        text: str,
        voice_id: str,
        account: str | None = None,
        model_id: str = "eleven_multilingual_v2",
        output_format: str = "mp3_44100_128",
        language_code: str | None = None,
        filename: str | None = None,
    ) -> dict:
        """Generate speech and save it to an audio file. Costs about 1 credit per character
        (less on some models). `voice_id` must come from list_voices or the user.
        `filename` is optional (relative names go in the output folder)."""
        def go(name):
            kwargs = dict(text=text, model_id=model_id, output_format=output_format)
            if language_code:
                kwargs["language_code"] = language_code
            return b"".join(client(name).text_to_speech.convert(voice_id, **kwargs))

        name, audio = run_with_fallback(account, len(text), go)
        path = output_path("tts", filename, ext_for(output_format))
        path.write_bytes(audio)
        return {"account_used": name, "file": str(path), "bytes": len(audio), "characters": len(text)}

    @tool()
    def generate_sound_effect(
        prompt: str,
        account: str | None = None,
        duration_seconds: float | None = None,
        prompt_influence: float | None = None,
        output_format: str = "mp3_44100_128",
        filename: str | None = None,
    ) -> dict:
        """Generate a sound effect from a text description and save it. duration_seconds 0.5-30
        (omit to let the model decide)."""
        def go(name):
            kwargs = dict(text=prompt, output_format=output_format)
            if duration_seconds is not None:
                kwargs["duration_seconds"] = duration_seconds
            if prompt_influence is not None:
                kwargs["prompt_influence"] = prompt_influence
            return b"".join(client(name).text_to_sound_effects.convert(**kwargs))

        name, audio = run_with_fallback(account, 0, go)
        path = output_path("sfx", filename, ext_for(output_format))
        path.write_bytes(audio)
        return {"account_used": name, "file": str(path), "bytes": len(audio)}

    @tool()
    def speech_to_text(
        file_path: str,
        account: str | None = None,
        model_id: str = "scribe_v2",
        language_code: str | None = None,
        diarize: bool = False,
        save_transcript: bool = False,
    ) -> dict:
        """Transcribe a local audio/video file. diarize=True labels speakers.
        save_transcript=True also writes a .txt next to the output folder."""
        src = Path(file_path).expanduser()
        if not src.is_file():
            raise RuntimeError(f"File not found: {src}")

        def go(name):
            kwargs = dict(model_id=model_id, diarize=diarize)
            if language_code:
                kwargs["language_code"] = language_code
            with src.open("rb") as f:
                return client(name).speech_to_text.convert(file=f, **kwargs)

        name, r = run_with_fallback(account, 0, go)
        out = {"account_used": name, "language": getattr(r, "language_code", None), "text": getattr(r, "text", None)}
        if diarize and getattr(r, "words", None):
            segs, cur = [], None
            for w in r.words:
                spk = getattr(w, "speaker_id", None)
                if cur is None or cur["speaker"] != spk:
                    cur = {"speaker": spk, "text": ""}
                    segs.append(cur)
                cur["text"] += w.text
            out["segments"] = [{"speaker": s["speaker"], "text": s["text"].strip()} for s in segs]
        if save_transcript and out["text"]:
            p = output_path("transcript_" + src.stem, None, "txt")
            p.write_text(out["text"])
            out["file"] = str(p)
        return out

    @tool()
    def set_default_account(account: str) -> dict:
        """Make one account the default for calls that don't name one, or 'auto' to pick
        the account with the most credits left each time."""
        cfg = load_config()
        if account != "auto" and account not in cfg["accounts"]:
            raise RuntimeError(f"Unknown account '{account}'. Known: {', '.join(cfg['accounts'])}")
        cfg["default"] = account
        save_config(cfg)
        return {"default": account}

    return mcp


# ---------------------------------------------------------------- CLI

def cli_add(name: str) -> None:
    if not NAME_RE.match(name):
        sys.exit("Account names: letters, digits, - _ . only (max 40).")
    print(f"Paste the API key for '{name}' when asked (it won't be shown), then press Enter.")
    if not store_key_interactively(name):
        sys.exit("The key was not stored.")
    cfg = load_config()
    if name not in cfg["accounts"]:
        cfg["accounts"].append(name)
    save_config(cfg)
    info = account_info(name, refresh=True)
    if info["ok"]:
        print(f"Added '{name}': {info['tier']}, {info['credits_remaining']:,} credits left, resets {info['resets']}.")
    else:
        print(f"Saved '{name}', but the key check failed: {info['error']}")


def cli_remove(name: str) -> None:
    cfg = load_config()
    cfg["accounts"] = [a for a in cfg["accounts"] if a != name]
    if cfg.get("default") == name:
        cfg["default"] = "auto"
    save_config(cfg)
    delete_key(name)
    print(f"Removed '{name}'.")


def cli_list() -> None:
    cfg = load_config()
    if not cfg["accounts"]:
        print("No accounts. Add one with: elevenlabs-multi-mcp add <name>")
    for n in cfg["accounts"]:
        i = account_info(n, refresh=True)
        star = " (default)" if cfg.get("default") == n else ""
        if i["ok"]:
            print(f"{n}{star}: {i['tier']}, {i['credits_remaining']:,}/{i['credits_limit']:,} left, resets {i['resets']}")
        else:
            print(f"{n}{star}: ERROR {i['error']}")
    print(f"Default: {cfg.get('default')}   Output folder: {cfg['output_dir']}")


def cli_install_skill() -> None:
    from importlib.resources import files

    src = files("elevenlabs_multi").joinpath("skill", "SKILL.md").read_text(encoding="utf-8")
    dest = Path.home() / ".claude" / "skills" / "elevenlabs-multi" / "SKILL.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(src, encoding="utf-8")
    print(f"Skill installed: {dest}")


def main() -> None:
    args = sys.argv[1:]
    if not args or args[0] == "serve":
        build_server().run()
    elif args[0] == "add" and len(args) == 2:
        cli_add(args[1])
    elif args[0] == "remove" and len(args) == 2:
        cli_remove(args[1])
    elif args[0] == "install-skill":
        cli_install_skill()
    elif args[0] == "list":
        cli_list()
    elif args[0] == "default" and len(args) == 2:
        cfg = load_config()
        if args[1] != "auto" and args[1] not in cfg["accounts"]:
            sys.exit(f"Unknown account '{args[1]}'.")
        cfg["default"] = args[1]
        save_config(cfg)
        print(f"Default account: {args[1]}")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
