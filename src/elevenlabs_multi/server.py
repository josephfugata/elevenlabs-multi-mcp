"""One MCP server for many ElevenLabs accounts (macOS, Windows, Linux). Standard library only.

It talks to the ElevenLabs REST API with plain HTTPS requests and learns what the API can do
from ElevenLabs' own published API description (see spec.py), so new ElevenLabs features are
usable without updating this package.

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
  elevenlabs-multi-mcp search <words>    search ElevenLabs' API description
  elevenlabs-multi-mcp describe <operation>
  elevenlabs-multi-mcp call <operation> ['<json params>'] [--account NAME] [--confirm-delete]
  elevenlabs-multi-mcp refresh-spec      download ElevenLabs' API description now
"""

from __future__ import annotations

import getpass
import json
import mimetypes
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

__version__ = "0.2.0"
KEYCHAIN_SERVICE = "elevenlabs-multi"
IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
API_BASE = os.environ.get("ELEVENLABS_API_BASE", "https://api.elevenlabs.io").rstrip("/")
USER_AGENT = f"elevenlabs-multi-mcp/{__version__}"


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


_keys: dict = {}


def get_key(name: str) -> str:
    env = os.environ.get(env_key_name(name))
    if env:
        return env
    if name in _keys:
        return _keys[name]
    key = None
    if IS_MAC:
        # The `security` CLI made these items, so reading them back with it never
        # triggers a Keychain "allow access" dialog.
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,  # never touch the MCP stdin pipe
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
    _keys[name] = key
    return key


def store_key_interactively(name: str) -> bool:
    """Ask for the key with hidden input and save it. The key never appears in argv."""
    _keys.pop(name, None)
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
    _keys.pop(name, None)
    if IS_MAC:
        subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name],
                       capture_output=True)
        return
    try:
        _keyring().delete_password(KEYCHAIN_SERVICE, name)
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP

class ApiError(Exception):
    """An HTTP error answer from ElevenLabs. `body` is the parsed JSON (or text) it sent."""

    def __init__(self, status_code, body):
        self.status_code = status_code
        self.body = body
        super().__init__(f"HTTP {status_code}: {body}")


class NetworkError(Exception):
    """Could not reach ElevenLabs at all (same for every account, so no fallback)."""


EXT_BY_TYPE = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav",
    "audio/ogg": "ogg", "audio/opus": "opus", "audio/flac": "flac", "audio/basic": "ulaw",
    "audio/pcm": "pcm", "audio/L16": "pcm", "audio/aac": "aac", "audio/mp4": "m4a",
    "video/mp4": "mp4", "application/zip": "zip", "image/png": "png", "image/jpeg": "jpg",
    "application/pdf": "pdf", "text/srt": "srt", "text/vtt": "vtt",
}


def _multipart(fields: list[tuple[str, object]]):
    """Encode form fields; Path values are streamed from disk, not read into memory."""
    boundary = "elevenlabs-multi-" + uuid.uuid4().hex
    chunks: list = []
    for name, value in fields:
        name_q = str(name).replace('"', "%22")
        if isinstance(value, Path):
            ctype = mimetypes.guess_type(value.name)[0] or "application/octet-stream"
            fname = value.name.replace('"', "%22")
            chunks.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name_q}"; '
                           f'filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n').encode())
            chunks.append(value)
            chunks.append(b"\r\n")
        else:
            chunks.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name_q}"\r\n\r\n'
                           f"{value}\r\n").encode())
    chunks.append(f"--{boundary}--\r\n".encode())
    length = sum(c.stat().st_size if isinstance(c, Path) else len(c) for c in chunks)

    def body():
        for c in chunks:
            if isinstance(c, Path):
                with c.open("rb") as f:
                    while block := f.read(1 << 16):
                        yield block
            else:
                yield c

    return body(), f"multipart/form-data; boundary={boundary}", length


def _error_detail(raw: bytes):
    try:
        body = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:2000]
    return body


def http(account: str, method: str, path: str, *, query: dict | None = None, json_body=None,
         form: list | None = None, save_as=None, timeout: int = 600) -> dict:
    """One request to ElevenLabs as `account`.

    Returns {"json": ...} for JSON/text answers, or {"file": path, "bytes": n, "content_type": t}
    for binary answers (streamed to disk via save_as(content_type) -> Path).
    """
    q = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in (query or {}).items() if v is not None}
    url = API_BASE + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
    headers = {"xi-api-key": get_key(account), "User-Agent": USER_AGENT, "Accept": "*/*"}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data, headers["Content-Type"], length = _multipart(form)
        headers["Content-Length"] = str(length)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, _error_detail(e.read())) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NetworkError(f"Could not reach ElevenLabs: {getattr(e, 'reason', e)}") from None
    with resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
        info = {k.lower(): v for k, v in resp.headers.items()
                if k.lower() in ("request-id", "history-item-id", "character-cost", "x-character-count")}
        if not ctype or "json" in ctype or ctype.startswith("text/") and ctype not in EXT_BY_TYPE:
            raw = resp.read()
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw.decode("utf-8", "replace")
            return {"json": body, **({"headers": info} if info else {})}
        dest = Path(save_as(ctype) if save_as else output_path("download", None, EXT_BY_TYPE.get(ctype, "bin")))
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        size = 0
        with tmp.open("wb") as f:
            while block := resp.read(1 << 16):
                f.write(block)
                size += len(block)
        os.replace(tmp, dest)
        return {"file": str(dest), "bytes": size, "content_type": ctype, **({"headers": info} if info else {})}


# ---------------------------------------------------------------- accounts / credits

_subs: dict = {}  # name -> (fetched_at, info dict)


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
        s = http(name, "GET", "/v1/user/subscription", timeout=30)["json"] or {}
        used, limit = s.get("character_count") or 0, s.get("character_limit") or 0
        info = {
            "account": name,
            "ok": True,
            "tier": s.get("tier"),
            "status": s.get("status"),
            "credits_used": used,
            "credits_limit": limit,
            "credits_remaining": max(limit - used, 0),
            "resets": fmt_time(s.get("next_character_count_reset_unix")),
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
        if isinstance(detail, list):  # FastAPI validation errors
            detail = "; ".join(
                f"{'.'.join(str(x) for x in d.get('loc', [])[1:])}: {d.get('msg')}" if isinstance(d, dict) else str(d)
                for d in detail[:8]
            )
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

    A named account is tried once. In auto mode, a failure such as voice-not-found,
    quota-exceeded or a bad key moves on to the next account; ElevenLabs only charges
    for successful generations. A malformed request (400/422), a server error (5xx) or
    no network would fail the same way everywhere, so those stop at once.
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
            if isinstance(e, NetworkError) or (status is not None and (status >= 500 or status in (400, 422))):
                break
    raise RuntimeError("All tried accounts failed -> " + " | ".join(errors))


def output_path(prefix: str, filename: str | None, ext: str) -> Path:
    out_dir = Path(load_config()["output_dir"]).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    if filename:
        p = Path(filename).expanduser()
        p = p if p.is_absolute() else out_dir / p
        return p if p.suffix else p.with_suffix("." + ext)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    p = out_dir / f"{prefix}_{stamp}.{ext}"
    n = 2
    while p.exists():
        p = out_dir / f"{prefix}_{stamp}_{n}.{ext}"
        n += 1
    return p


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


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def main() -> None:
    args = sys.argv[1:]
    try:
        if not args or args[0] == "serve":
            from .rpc import serve

            serve()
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
        elif args[0] == "refresh-spec":
            from . import spec

            meta = spec.refresh_now()
            print(f"{meta['operations']} operations, fetched {fmt_time(meta['fetched_at'])}, "
                  f"last changed {fmt_time(meta['changed_at'])}")
        elif args[0] in ("search", "describe", "call") and len(args) >= 2:
            from . import tools

            if args[0] == "search":
                _print_json(tools.search_api(" ".join(args[1:])))
            elif args[0] == "describe":
                _print_json(tools.describe_api(args[1]))
            else:
                rest, account, confirm = args[2:], None, False
                if "--account" in rest:
                    i = rest.index("--account")
                    account = rest[i + 1]
                    rest = rest[:i] + rest[i + 2:]
                if "--confirm-delete" in rest:
                    rest.remove("--confirm-delete")
                    confirm = True
                params = json.loads(rest[0]) if rest else {}
                _print_json(tools.call_api(args[1], params, account=account, confirm_delete=confirm))
        else:
            print(__doc__)
            sys.exit(1)
    except (RuntimeError, ApiError, NetworkError) as e:
        sys.exit(f"Error: {short_error(e)}")


if __name__ == "__main__":
    main()
