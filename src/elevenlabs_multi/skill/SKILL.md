---
name: elevenlabs-multi
description: Use ElevenLabs across several accounts without switching — text to speech, sound effects, transcription, voices, credits left per account, and any other ElevenLabs API feature (music, dubbing, voice changer, voice design/cloning, audio isolation, history) — through the elevenlabs-multi MCP server. Use whenever the user asks for a voiceover, narration, TTS, a sound effect, music, a transcript of audio/video, ElevenLabs voices, or how many ElevenLabs credits an account has; or wants to set up, add, remove or troubleshoot ElevenLabs accounts/API keys on macOS or Windows.
---

# ElevenLabs across many accounts

The `elevenlabs-multi` MCP server holds every ElevenLabs account the user has added. Its tools
are named `mcp__elevenlabs-multi__*`. Prefer them over a single-account ElevenLabs connector,
which needs re-authorizing to change account.

## Picking the account

Every tool takes `account`:
- **a name** (from `list_accounts`): use exactly that account. Do this whenever the user names
  one ("use the client account"), and for anything that uses a cloned/custom voice, which exists
  only on the account that made it.
- **`"auto"`**: the account with the most credits left; if a generation fails there (voice not
  found, quota), the server tries the next one. ElevenLabs only charges for successful generations.
- **left out**: the user's default (`set_default_account`; starts as `auto`).

Say which account was used — every result has `account_used`.

## Workflow

1. Not sure which accounts exist or how many credits they have? Call `list_accounts` first.
   Times in it are already in the user's display time zone.
2. Speech needs a `voice_id`. Get it from `list_voices` on the account you'll use (or from the
   user) — never from memory. Premade voices exist on every account; cloned ones don't.
3. Call `text_to_speech`, `generate_sound_effect` or `speech_to_text`. Audio is saved to the
   output folder (default `~/Downloads/ElevenLabs`); give the user the returned `file` path.
   Pass `filename` when the user wants a specific name.

## Anything else ElevenLabs can do

The server reads ElevenLabs' own published API description (refreshed daily), so every ElevenLabs
feature is reachable, including ones newer than this guide. Never guess endpoints or fields from memory:

1. `search_api(query)`: find the operation ("music", "voice changer", "dubbing", "isolate voice").
   An empty query lists every area of the API.
2. `describe_api(operation)`: read its exact parameters, body fields, allowed values and what it returns.
3. `call_api(operation, params, account)`: path/query parameters and body fields all go in `params`
   by name; file fields take local file paths. Audio and other binary answers are saved to a file.
   Deleting anything needs `confirm_delete=true`, and only after the user said yes.

If `call_api` returns `HTTP 422`, the message names the field that's wrong: fix it from
`describe_api` and call again (a 422 spends nothing). If a result carries `warning`, the API
description couldn't be refreshed and an older copy was used.

Rules:
- Generations spend credits. **Never repeat a generation call to retry**; if it failed, read the
  error, fix the cause, and only then call again — and say so.
- Text to speech costs roughly one credit per character. For long scripts, check
  `list_accounts` first and tell the user which account will pay for it.
- Default TTS model is `eleven_multilingual_v2`; get others from `list_models`.
  Default transcription model is `scribe_v2`.

## Setup and troubleshooting

Keys are never typed into chat. Each account's key lives in the OS secret store (macOS Keychain,
Windows Credential Manager, Linux Secret Service); the config file only holds account names.
If the user pastes a key into chat, don't use or repeat it: tell them to add it with the command
below and to consider rotating it.

**Install** (needs [uv](https://docs.astral.sh/uv/); no GitHub account needed):

macOS / Linux:
```bash
uv tool install git+https://github.com/josephfugata/elevenlabs-multi-mcp
claude mcp add --scope user elevenlabs-multi -- elevenlabs-multi-mcp
elevenlabs-multi-mcp install-skill
```

Windows (PowerShell):
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv tool install git+https://github.com/josephfugata/elevenlabs-multi-mcp
claude mcp add --scope user elevenlabs-multi -- elevenlabs-multi-mcp
elevenlabs-multi-mcp install-skill
```
If Windows says the command isn't found, run `uv tool update-shell`, open a new terminal, and retry.

**Add / manage accounts** — the user runs these in a real terminal (the key prompt is hidden
input, so it does not work in a non-interactive shell or Claude Code's `!` box; open a terminal
tab for them instead):
```
elevenlabs-multi-mcp add <name>        # paste the key at the hidden prompt
elevenlabs-multi-mcp list              # credits left per account
elevenlabs-multi-mcp default <name|auto>
elevenlabs-multi-mcp remove <name>
```
New accounts are picked up at once; a brand-new MCP registration needs a new Claude session.

**Update:** `uv tool upgrade elevenlabs-multi-mcp` (or `uv tool install --force git+…`), then
`elevenlabs-multi-mcp install-skill` again.

**Config file:** `~/.config/elevenlabs-multi/config.json` (macOS/Linux) or
`%APPDATA%\elevenlabs-multi\config.json` (Windows). Optional keys: `"output_dir"`, and
`"timezone"` (e.g. `"Asia/Manila"`) for the reset times shown by `list_accounts`.

**Errors:**
- `No API key found for account 'x'` → run `elevenlabs-multi-mcp add x` in a terminal.
- `HTTP 401` → wrong or revoked key: run `add` again with a fresh key from the ElevenLabs
  dashboard (Profile → API keys).
- `No account has N credits left` → every account is low; show `list_accounts` and ask the user.
- `voice_not_found` on a named account → the voice belongs to another account; use `list_voices`.
