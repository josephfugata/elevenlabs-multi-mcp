"""ElevenLabs' own API description (OpenAPI), cached on disk as a small line-per-operation index.

The long-running MCP server never parses the 3 MB description itself: a refresh runs in a
short-lived child process (`elevenlabs-multi-mcp refresh-spec`), which writes `ops.jsonl`
(one resolved operation per line) and `meta.json`. Searching and describing then read that
file line by line, so the server's memory stays small.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

SPEC_URL = os.environ.get("ELEVENLABS_OPENAPI_URL", "https://api.elevenlabs.io/openapi.json")
MAX_AGE_SECONDS = 24 * 3600
METHODS = ("get", "post", "put", "patch", "delete")
MAX_DEPTH = 6          # how deep $refs are expanded in describe_api output
TEXT_LIMIT = 400       # longest description kept per field


def cache_dir() -> Path:
    if os.environ.get("ELEVENLABS_MULTI_CACHE"):
        return Path(os.environ["ELEVENLABS_MULTI_CACHE"]).expanduser()
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "elevenlabs-multi"
    base = os.environ.get("XDG_CACHE_HOME") or "~/.cache"
    return Path(base).expanduser() / "elevenlabs-multi"


def ops_path() -> Path:
    return cache_dir() / "ops.jsonl"


def meta_path() -> Path:
    return cache_dir() / "meta.json"


def read_meta() -> dict:
    try:
        return json.loads(meta_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- building the index (child process)

def _short(text):
    if not isinstance(text, str):
        return text
    text = " ".join(text.split())
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…"


def _resolve(node, schemas, depth=0, seen=()):
    """Inline $refs (bounded), drop noise, shorten descriptions, fold `anyOf [X, null]` into X."""
    if isinstance(node, list):
        return [_resolve(n, schemas, depth, seen) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[-1]
        if name in seen or depth >= MAX_DEPTH:
            return {"type": "object", "title": name, "note": "nested schema not expanded"}
        return _resolve(schemas.get(name, {}), schemas, depth + 1, seen + (name,))
    out = {}
    for k, v in node.items():
        if k in ("example", "examples", "x-fern-sdk-group-name", "x-fern-sdk-method-name",
                 "x-fern-ignore", "x-fern-type-name", "discriminator", "x-fern-availability"):
            continue
        if k in ("description", "title", "summary"):
            out[k] = _short(v)
        elif k == "enum" and isinstance(v, list) and len(v) > 60:
            out[k] = v[:60] + [f"… {len(v) - 60} more"]
        elif k in ("properties",) and isinstance(v, dict):
            out[k] = {pk: _resolve(pv, schemas, depth + 1, seen) for pk, pv in v.items()}
        else:
            out[k] = _resolve(v, schemas, depth, seen)
    any_of = out.get("anyOf")
    if isinstance(any_of, list):
        rest = [s for s in any_of if not (isinstance(s, dict) and s.get("type") == "null")]
        if len(rest) == 1 and len(rest) < len(any_of):
            merged = dict(rest[0]) if isinstance(rest[0], dict) else {}
            merged.update({k: v for k, v in out.items() if k != "anyOf"})
            merged["nullable"] = True
            out = merged
    return out


def _is_file_schema(s) -> bool:
    if not isinstance(s, dict):
        return False
    if s.get("format") == "binary" or s.get("contentMediaType"):
        return True
    if s.get("type") == "array":
        return _is_file_schema(s.get("items"))
    return any(_is_file_schema(x) for x in s.get("anyOf", []) + s.get("oneOf", []))


def build_ops(spec: dict) -> list[dict]:
    schemas = spec.get("components", {}).get("schemas", {})
    ops = []
    for path, item in spec.get("paths", {}).items():
        shared = item.get("parameters", [])
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            params = []
            for p in shared + op.get("parameters", []):
                p = _resolve(p, schemas)
                if p.get("in") == "header" and p.get("name", "").lower() == "xi-api-key":
                    continue  # the server adds the key itself
                params.append({
                    "name": p.get("name"), "in": p.get("in"), "required": bool(p.get("required")),
                    "description": _short(p.get("description")), "schema": p.get("schema"),
                })
            body = None
            rb = op.get("requestBody")
            if rb:
                content = rb.get("content", {})
                ctype = next(iter(content), "application/json")
                schema = _resolve(content.get(ctype, {}).get("schema", {}), schemas)
                kind = ("multipart" if "multipart" in ctype else
                        "form" if "x-www-form-urlencoded" in ctype else
                        "json" if "json" in ctype else "raw")
                props = schema.get("properties", {}) if isinstance(schema, dict) else {}
                body = {
                    "type": kind,
                    "content_type": ctype,
                    "required": bool(rb.get("required")),
                    "required_fields": schema.get("required", []) if isinstance(schema, dict) else [],
                    "file_fields": [k for k, v in props.items() if _is_file_schema(v)],
                    "schema": schema,
                }
            responses = {code: list(r.get("content", {}).keys())
                         for code, r in op.get("responses", {}).items() if str(code).startswith("2")}
            entry = {
                "id": op.get("operationId") or f"{method}_{path}",
                "method": method.upper(),
                "path": path,
                "summary": _short(op.get("summary")),
                "tags": op.get("tags", []),
                "deprecated": bool(op.get("deprecated")),
                "description": _short(op.get("description")),
                "params": params,
                "body": body,
                "responses": responses,
            }
            entry["_text"] = " ".join(
                [entry["id"], path, entry["summary"] or "", " ".join(entry["tags"]), entry["description"] or ""]
            ).lower()
            ops.append(entry)
    return ops


def download_spec(url: str = SPEC_URL, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "elevenlabs-multi-mcp"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return raw


def write_index(raw: bytes, source: str = SPEC_URL) -> dict:
    """Parse the description and (re)write ops.jsonl + meta.json atomically. Returns the new meta."""
    digest = hashlib.sha256(raw).hexdigest()
    old = read_meta()
    now = int(time.time())
    if old.get("sha256") == digest and ops_path().exists():
        old["fetched_at"] = now
        _write_atomic(meta_path(), json.dumps(old, indent=1))
        return old
    spec = json.loads(raw)
    ops = build_ops(spec)
    lines = "\n".join(json.dumps(o, ensure_ascii=False, separators=(",", ":")) for o in ops) + "\n"
    _write_atomic(ops_path(), lines)
    meta = {
        "source": source,
        "sha256": digest,
        "fetched_at": now,
        "changed_at": now,
        "api_version": spec.get("info", {}).get("version"),
        "operations": len(ops),
        "previous_operations": old.get("operations"),
    }
    _write_atomic(meta_path(), json.dumps(meta, indent=1))
    return meta


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def refresh_now() -> dict:
    """Run in the child process: download, index, report."""
    return write_index(download_spec())


# ---------------------------------------------------------------- using the index (server process)

def ensure_fresh(force: bool = False) -> dict:
    """Refresh in a child process when the index is missing, older than a day, or forced.

    If a refresh fails but an older index exists, keep using it and say so in `warning`.
    """
    meta = read_meta()
    stale = force or not ops_path().exists() or time.time() - meta.get("fetched_at", 0) > MAX_AGE_SECONDS
    if not stale:
        return meta
    cmd = [sys.executable, "-m", "elevenlabs_multi", "refresh-spec"]
    try:
        # stdin=DEVNULL matters on Windows: the server's main thread is blocked reading its own
        # stdin pipe, and a child inheriting that handle hangs in CreateProcess until it's freed.
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        err = None if r.returncode == 0 else (r.stderr.strip().splitlines() or ["refresh failed"])[-1]
    except Exception as e:  # timeout, missing interpreter...
        err = str(e)
    meta = read_meta()
    if err:
        if not ops_path().exists():
            raise RuntimeError(f"Could not download ElevenLabs' API description ({SPEC_URL}): {err}")
        meta = dict(meta, warning=f"Refresh failed, using the copy from {_age(meta)}: {err}")
    return meta


def _age(meta: dict) -> str:
    t = meta.get("fetched_at")
    if not t:
        return "an unknown time"
    hours = (time.time() - t) / 3600
    return f"{hours:.0f} hours ago" if hours < 48 else f"{hours / 24:.0f} days ago"


def iter_ops():
    with ops_path().open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def find_op(ref: str) -> dict:
    """Find by operation id, or by 'METHOD /path'."""
    ref = ref.strip()
    m = re.match(r"^(GET|POST|PUT|PATCH|DELETE)\s+(\S+)$", ref, re.I)
    for op in iter_ops():
        if op["id"] == ref or (m and op["method"] == m.group(1).upper() and op["path"] == m.group(2)):
            op.pop("_text", None)
            return op
    close = [h["operation"] for h in search(ref.replace("_", " "), 5)["results"]]
    raise RuntimeError(f"Unknown operation '{ref}'. Closest matches: {', '.join(close) or 'none'}. "
                       "Use search_api to find the right one.")


def search(query: str, limit: int = 15) -> dict:
    words = [w for w in re.split(r"[^a-z0-9]+", (query or "").lower()) if w]
    if not words:  # no query: an overview of what the API covers
        tags: dict[str, int] = {}
        for op in iter_ops():
            for t in op["tags"] or ["(untagged)"]:
                tags[t] = tags.get(t, 0) + 1
        return {"areas": [{"tag": t, "operations": n} for t, n in sorted(tags.items())],
                "hint": "Search with words such as 'music', 'dubbing', 'voice design', 'history'."}
    phrase_id, phrase_path = "_".join(words), "-".join(words)
    phrase_text = " ".join(words)
    scored = []
    for op in iter_ops():
        text, oid, path = op["_text"], op["id"].lower(), op["path"].lower()
        hits = [w for w in words if w in text]
        if not hits:
            continue
        score = len(hits) * 10
        if len(words) > 1 and (phrase_id in oid or phrase_path in path
                               or phrase_text in (op["summary"] or "").lower()):
            score += 25  # the words in this order: "text to speech" is not "speech to text"
        score += sum(3 for w in words if w in oid) + sum(2 for w in words if w in path)
        score += sum(2 for w in words if w in (op["summary"] or "").lower())
        score -= 15 if op["deprecated"] else 0
        score -= 2 * path.count("{")  # prefer simpler endpoints when tied
        scored.append((score, op))
    scored.sort(key=lambda s: -s[0])
    results = [{
        "operation": op["id"],
        "method": op["method"],
        "path": op["path"],
        "summary": op["summary"],
        **({"deprecated": True} if op["deprecated"] else {}),
    } for _, op in scored[: max(1, min(limit, 50))]]
    return {"results": results, "total_matches": len(scored)}


def describe(ref: str) -> dict:
    op = find_op(ref)
    out = {k: op[k] for k in ("id", "method", "path", "summary", "description", "tags") if op.get(k)}
    if op["deprecated"]:
        out["deprecated"] = True
    out["params"] = op["params"]
    if op["body"]:
        out["body"] = op["body"]
    out["success_responses"] = op["responses"]
    out["how_to_call"] = (
        "call_api(operation=<id>, params={...}): path and query parameters go in params by name; "
        "every other key goes into the request body. For multipart bodies, give file fields "
        f"({', '.join(op['body']['file_fields']) if op['body'] and op['body']['file_fields'] else 'none here'}) "
        "as local file paths. Audio/binary responses are saved to a file."
    )
    return out
