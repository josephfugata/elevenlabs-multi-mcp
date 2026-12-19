"""The tools: one definition each (name, description, input schema, handler).

The MCP server (rpc.py) and the command line (server.main) both use these, so they can't drift.
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

from . import spec
from .server import (EXT_BY_TYPE, candidates, http, load_config, output_path, run_with_fallback,
                     save_config, account_info)

INSTRUCTIONS = (
    "ElevenLabs across several of the user's accounts. Every tool takes `account`: a name from "
    "list_accounts, or 'auto' to use the account with the most credits left (falling back to the "
    "next one if a generation fails there). Generations spend credits: never repeat a call just to "
    "retry. Cloned/custom voices exist only on the account that made them, so use list_voices on "
    "that account to get voice IDs. Audio files are saved to disk and the path is returned.\n"
    "Everyday jobs have their own tools (text_to_speech, generate_sound_effect, speech_to_text). "
    "For ANY other ElevenLabs feature (music, dubbing, voice design/cloning, audio isolation, "
    "history, agents, ...), use search_api -> describe_api -> call_api: they read ElevenLabs' own "
    "published API description (refreshed daily), so they always match the live API."
)

JSON_INLINE_LIMIT = 60_000  # bigger JSON answers are saved to a file instead

TOOLS: dict[str, dict] = {}


def tool(description: str, properties: dict, required: list[str] | None = None):
    def deco(fn):
        TOOLS[fn.__name__] = {
            "fn": fn,
            "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required or [], "additionalProperties": False},
        }
        return fn
    return deco


ACCOUNT = {"type": "string", "description": "Account name from list_accounts, or 'auto'. Omit for the default."}
FILENAME = {"type": "string", "description": "Optional output file name (relative names go in the output folder)."}


def _ext(output_format: str | None, ctype: str) -> str:
    if output_format:
        return output_format.split("_")[0]
    return EXT_BY_TYPE.get(ctype, "bin")


# ---------------------------------------------------------------- accounts

@tool("List the configured ElevenLabs accounts with tier, credits used/left and next reset time. "
      "Set refresh=true to bypass the 60-second cache.",
      {"refresh": {"type": "boolean", "default": False}})
def list_accounts(refresh: bool = False):
    cfg = load_config()
    rows = [dict(account_info(n, refresh)) for n in cfg["accounts"]]
    for r in rows:
        r["is_default"] = r["account"] == cfg.get("default")
    return rows or [{"note": "No accounts yet. Run in a terminal: elevenlabs-multi-mcp add <name>"}]


@tool("Make one account the default for calls that don't name one, or 'auto' to pick the account "
      "with the most credits left each time.",
      {"account": {"type": "string"}}, ["account"])
def set_default_account(account: str):
    cfg = load_config()
    if account != "auto" and account not in cfg["accounts"]:
        raise RuntimeError(f"Unknown account '{account}'. Known: {', '.join(cfg['accounts'])}")
    cfg["default"] = account
    save_config(cfg)
    return {"default": account}


# ---------------------------------------------------------------- everyday shortcuts

@tool("List voices available on one account (premade, cloned, generated, library voices added to it). "
      "`search` filters by name/description. Use a specific account name, not 'auto'.",
      {"account": {"type": "string"}, "search": {"type": "string"},
       "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100}},
      ["account"])
def list_voices(account: str, search: str | None = None, limit: int = 30):
    name = candidates(account)[0]
    r = http(name, "GET", "/v2/voices", query={"search": search, "page_size": min(max(limit, 1), 100)})["json"]
    return [
        {
            "voice_id": v.get("voice_id"),
            "name": v.get("name"),
            "category": v.get("category"),
            "labels": v.get("labels"),
            "description": (v.get("description") or "")[:160] or None,
        }
        for v in (r or {}).get("voices", [])
    ]


@tool("List text-to-speech models (id, name, languages) available to an account.", {"account": ACCOUNT})
def list_models(account: str | None = None):
    name = candidates(account)[0]
    return [
        {
            "model_id": m.get("model_id"),
            "name": m.get("name"),
            "can_do_tts": m.get("can_do_text_to_speech"),
            "languages": [l.get("language_id") for l in (m.get("languages") or [])][:40],
        }
        for m in http(name, "GET", "/v1/models")["json"] or []
    ]


@tool("Generate speech and save it to an audio file. Costs about 1 credit per character (less on some "
      "models). `voice_id` must come from list_voices or the user. For options not listed here "
      "(voice_settings, seed, previous_text...), use call_api with operation 'text_to_speech_full'.",
      {"text": {"type": "string"}, "voice_id": {"type": "string"}, "account": ACCOUNT,
       "model_id": {"type": "string", "default": "eleven_multilingual_v2"},
       "output_format": {"type": "string", "default": "mp3_44100_128"},
       "language_code": {"type": "string"}, "filename": FILENAME},
      ["text", "voice_id"])
def text_to_speech(text: str, voice_id: str, account: str | None = None,
                   model_id: str = "eleven_multilingual_v2", output_format: str = "mp3_44100_128",
                   language_code: str | None = None, filename: str | None = None):
    body = {"text": text, "model_id": model_id}
    if language_code:
        body["language_code"] = language_code

    def go(name):
        return http(name, "POST", f"/v1/text-to-speech/{urllib.parse.quote(voice_id, safe='')}",
                    query={"output_format": output_format}, json_body=body,
                    save_as=lambda ct: output_path("tts", filename, _ext(output_format, ct)))

    name, r = run_with_fallback(account, len(text), go)
    _expect_file(r)
    return {"account_used": name, "file": r["file"], "bytes": r["bytes"], "characters": len(text)}


@tool("Generate a sound effect from a text description and save it. duration_seconds 0.5-30 "
      "(omit to let the model decide).",
      {"prompt": {"type": "string"}, "account": ACCOUNT, "duration_seconds": {"type": "number"},
       "prompt_influence": {"type": "number"},
       "output_format": {"type": "string", "default": "mp3_44100_128"}, "filename": FILENAME},
      ["prompt"])
def generate_sound_effect(prompt: str, account: str | None = None, duration_seconds: float | None = None,
                          prompt_influence: float | None = None, output_format: str = "mp3_44100_128",
                          filename: str | None = None):
    body = {"text": prompt}
    if duration_seconds is not None:
        body["duration_seconds"] = duration_seconds
    if prompt_influence is not None:
        body["prompt_influence"] = prompt_influence

    def go(name):
        return http(name, "POST", "/v1/sound-generation", query={"output_format": output_format},
                    json_body=body, save_as=lambda ct: output_path("sfx", filename, _ext(output_format, ct)))

    name, r = run_with_fallback(account, 0, go)
    _expect_file(r)
    return {"account_used": name, "file": r["file"], "bytes": r["bytes"]}


@tool("Transcribe a local audio/video file. diarize=true labels speakers. save_transcript=true also "
      "writes a .txt into the output folder.",
      {"file_path": {"type": "string"}, "account": ACCOUNT,
       "model_id": {"type": "string", "default": "scribe_v2"}, "language_code": {"type": "string"},
       "diarize": {"type": "boolean", "default": False},
       "save_transcript": {"type": "boolean", "default": False}},
      ["file_path"])
def speech_to_text(file_path: str, account: str | None = None, model_id: str = "scribe_v2",
                   language_code: str | None = None, diarize: bool = False, save_transcript: bool = False):
    src = Path(file_path).expanduser()
    if not src.is_file():
        raise RuntimeError(f"File not found: {src}")
    form = [("model_id", model_id), ("diarize", "true" if diarize else "false"), ("file", src)]
    if language_code:
        form.append(("language_code", language_code))

    name, r = run_with_fallback(account, 0, lambda n: http(n, "POST", "/v1/speech-to-text", form=form))
    data = r.get("json") or {}
    out = {"account_used": name, "language": data.get("language_code"), "text": data.get("text")}
    words = data.get("words") or []
    if diarize and words:
        segs, cur = [], None
        for w in words:
            spk = w.get("speaker_id")
            if cur is None or cur["speaker"] != spk:
                cur = {"speaker": spk, "text": ""}
                segs.append(cur)
            cur["text"] += w.get("text", "")
        out["segments"] = [{"speaker": s["speaker"], "text": s["text"].strip()} for s in segs]
    if save_transcript and out["text"]:
        p = output_path("transcript_" + src.stem, None, "txt")
        p.write_text(out["text"], encoding="utf-8")
        out["file"] = str(p)
    return out


def _expect_file(r: dict) -> None:
    if "file" not in r:
        raise RuntimeError(f"Expected audio, got: {json.dumps(r.get('json'))[:500]}")


# ---------------------------------------------------------------- the whole API, from ElevenLabs' own description

@tool("Search ElevenLabs' official API description (all ~600 operations, refreshed daily) for a "
      "capability, e.g. 'music', 'dubbing', 'voice design', 'audio isolation', 'history'. "
      "Leave query empty for an overview of every area. Then use describe_api on a result.",
      {"query": {"type": "string", "default": ""},
       "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50}})
def search_api(query: str = "", limit: int = 15):
    meta = spec.ensure_fresh()
    out = spec.search(query, limit)
    out["api_description"] = _meta_note(meta)
    return out


@tool("Show exactly how to call one ElevenLabs operation: its parameters, request body fields "
      "(with types, defaults, allowed values) and response types, straight from ElevenLabs' API "
      "description. `operation` is an id from search_api (or 'METHOD /path').",
      {"operation": {"type": "string"}}, ["operation"])
def describe_api(operation: str):
    meta = spec.ensure_fresh()
    out = spec.describe(operation)
    out["api_description"] = _meta_note(meta)
    return out


@tool("Call any ElevenLabs API operation as one of the user's accounts. `params` holds path and query "
      "parameters by name plus the request body fields (check describe_api first). For multipart "
      "uploads, give file fields as local file paths. Audio and other binary answers are saved to a "
      "file and its path returned. Account rotation works as in the other tools. Operations that "
      "generate audio/video spend credits: never repeat a call just to retry. DELETE operations need "
      "confirm_delete=true; ask the user first.",
      {"operation": {"type": "string", "description": "Operation id from search_api, or 'METHOD /path'."},
       "params": {"type": "object", "default": {}, "additionalProperties": True},
       "account": ACCOUNT, "filename": FILENAME,
       "confirm_delete": {"type": "boolean", "default": False}},
      ["operation"])
def call_api(operation: str, params: dict | None = None, account: str | None = None,
             filename: str | None = None, confirm_delete: bool = False):
    meta = spec.ensure_fresh()
    op = spec.find_op(operation)
    if op["method"] == "DELETE" and not confirm_delete:
        raise RuntimeError(f"'{op['id']}' deletes data. Ask the user, then call again with confirm_delete=true.")
    request = build_request(op, dict(params or {}))
    text = (request.get("json_body") or {}).get("text") if isinstance(request.get("json_body"), dict) else None
    needed = len(text) if isinstance(text, str) else 0

    def go(name):
        return http(name, op["method"], request["path"], query=request["query"],
                    json_body=request.get("json_body"), form=request.get("form"),
                    save_as=lambda ct: output_path(op["id"], filename, EXT_BY_TYPE.get(ct, "bin")))

    name, r = run_with_fallback(account, needed, go)
    out = {"account_used": name, "operation": op["id"]}
    if "file" in r:
        out.update(file=r["file"], bytes=r["bytes"], content_type=r["content_type"])
    else:
        body = r.get("json")
        dumped = json.dumps(body, ensure_ascii=False)
        if len(dumped) > JSON_INLINE_LIMIT:
            p = output_path(op["id"], filename, "json")
            p.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
            out.update(file=str(p), note=f"Large answer ({len(dumped):,} characters) saved to file.",
                       preview=dumped[:2000])
        else:
            out["result"] = body
    if r.get("headers"):
        out["headers"] = r["headers"]
    if meta.get("warning"):
        out["warning"] = meta["warning"]
    return out


def build_request(op: dict, params: dict) -> dict:
    """Split call_api params into path / query / body using the operation's description."""
    path = op["path"]
    query = {}
    missing = []
    for p in op["params"]:
        name, where = p["name"], p["in"]
        if where == "path":
            if name in params:
                path = path.replace("{" + name + "}", urllib.parse.quote(str(params.pop(name)), safe=""))
            else:
                missing.append(name)
        elif where == "query" and name in params:
            query[name] = params.pop(name)
        elif where == "query" and p["required"]:
            missing.append(name)
    if missing:
        raise RuntimeError(f"Missing required parameter(s) for {op['id']}: {', '.join(missing)}. See describe_api.")

    body = op.get("body")
    out = {"path": path, "query": query}
    if not body:
        if params:
            known = [p["name"] for p in op["params"]]
            raise RuntimeError(f"{op['id']} takes no request body; unknown parameter(s): {', '.join(params)}. "
                               f"Known: {', '.join(known) or 'none'}.")
        return out
    props = (body.get("schema") or {}).get("properties") or {}
    # A single "body" key wraps the whole body (useful when the body isn't an object).
    if list(params) == ["body"] and "body" not in props:
        params = params["body"]
    if body["type"] == "multipart":
        form = []
        for k, v in params.items():
            values = v if isinstance(v, list) and k in body["file_fields"] else [v]
            for item in values:
                if k in body["file_fields"]:
                    f = Path(str(item)).expanduser()
                    if not f.is_file():
                        raise RuntimeError(f"File not found for '{k}': {f}")
                    form.append((k, f))
                elif isinstance(item, (dict, list)):
                    form.append((k, json.dumps(item)))
                elif isinstance(item, bool):
                    form.append((k, "true" if item else "false"))
                else:
                    form.append((k, str(item)))
        out["form"] = form
    elif body["type"] == "json":
        out["json_body"] = params
    else:
        raise RuntimeError(f"{op['id']} uses a {body['content_type']} body, which call_api doesn't send yet.")
    return out


def _meta_note(meta: dict) -> dict:
    from .server import fmt_time

    note = {"operations": meta.get("operations"), "fetched": fmt_time(meta.get("fetched_at")),
            "last_changed": fmt_time(meta.get("changed_at"))}
    if meta.get("warning"):
        note["warning"] = meta["warning"]
    return note


# ---------------------------------------------------------------- dispatch

def call(name: str, arguments: dict | None):
    if name not in TOOLS:
        raise RuntimeError(f"Unknown tool '{name}'. Tools: {', '.join(TOOLS)}")
    t = TOOLS[name]
    args = dict(arguments or {})
    allowed = t["inputSchema"]["properties"]
    extra = [k for k in args if k not in allowed]
    if extra:
        raise RuntimeError(f"Unknown argument(s) for {name}: {', '.join(extra)}. Allowed: {', '.join(allowed)}")
    missing = [k for k in t["inputSchema"]["required"] if args.get(k) in (None, "")]
    if missing:
        raise RuntimeError(f"Missing argument(s) for {name}: {', '.join(missing)}")
    return t["fn"](**args)


def tool_list() -> list[dict]:
    return [{"name": n, "description": t["description"], "inputSchema": t["inputSchema"]} for n, t in TOOLS.items()]
