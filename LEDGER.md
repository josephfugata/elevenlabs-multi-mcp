# Ledger

What changed, why, and how it was checked. Newest first. Times are Manila time (Asia/Manila).

## 0.2.0 fix, Sun Dec 20 2026, ~3:15 AM: Windows CI

**Why:** CI on Windows failed 2 tests. The daily refresh timed out (180 s) when started from
inside the running server. Separately, a test expected `audio/x-wav`, but Windows reports `audio/wav`.

**What changed:** child processes (`refresh-spec`, macOS `security`) start with
`stdin=DEVNULL`, so they don't inherit the server's busy stdin pipe. The refresh timeout went from
180 s to 120 s, and the test accepts both names for `.wav`.

**Verified:** 27 tests pass on macOS. Windows/Linux to be confirmed by this push's CI run.

## 0.2.0, Sun Dec 20 2026, ~3:00 AM: small, spec-driven server

**Why:** every Claude Code session starts its own copy of the server and keeps it until the session
ends. Measured on Sun Dec 20, ~2:20 AM: 8 copies running, ~55 MB each while idle and ~104 MB after
the first generation (about 490 MB in total). Most of that was the MCP framework (~55 MB) and the
ElevenLabs SDK (~50 MB, 27 MB on disk), which were used for only 6 REST calls.

**What changed:**
- No ElevenLabs SDK and no MCP framework. The MCP protocol is in `rpc.py` (standard library), and
  requests are plain HTTPS in `server.http()`, streamed to disk for audio.
- New tools `search_api`, `describe_api`, `call_api` read ElevenLabs' own API description
  (`api.elevenlabs.io/openapi.json`, 611 operations on Sun Dec 20 2026). `spec.py` downloads it at
  most once a day in a child process and writes a one-line-per-operation index to the cache.
- The 7 existing tools keep their names and inputs.
- Fallback rule tightened: 400/422 (malformed request) and network errors stop at once, like 5xx.
- `call_api` refuses DELETE operations unless `confirm_delete=true`.
- CLI: `search`, `describe`, `call`, `refresh-spec`. `python -m elevenlabs_multi` works.

**Verified:**
- 27 offline tests pass (1 Windows-only test skipped on macOS). They use a local fake ElevenLabs API
  and a full stdio session driven by the official `mcp` client.
- Real API, accounts `1` and `2`: `list`, `refresh-spec` (611 operations), `search`, `describe`,
  `list_voices`, `text_to_speech` (35 characters), `generate_sound_effect` (1 s),
  `speech_to_text` (transcript matched the text), and `call_api get_speech_history` (returned the
  new item). Audio checked with ffmpeg: voiceover 2.0 s, mean −16.5 dB, no silences; sound effect
  1.0 s, peak −0.4 dB.
- Installed tool, as Claude Code starts it: 15 MB idle, 19 MB after calls (was 55–104 MB).
  Installed size 172 KB (was 62 MB). The server exits when stdin closes.
