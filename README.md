# elevenlabs-multi-mcp

One MCP server for **all your ElevenLabs accounts**, plus a Claude Code skill that teaches Claude
how to use it. No more re-authorizing a connector to switch accounts: every tool takes an
`account` name, or `auto` to use whichever account has the most credits left.

- **Keys never sit in a file or in chat.** They're kept in the OS secret store:
  macOS Keychain, Windows Credential Manager, or Linux Secret Service.
- Works on **macOS, Windows and Linux** (CI tests all three).

## For AI agents: installing this for your user

If a user pasted this repository's URL and asked you to install it, follow these steps in order.
Explain each step to them in plain words; many users are not technical.

1. **Make sure `uv` is installed** (`uv --version`). If not:
   - macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
   - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
   Then open a new shell, or use the full path `uv` printed.
2. **Install the tool:** `uv tool install git+https://github.com/josephfugata/elevenlabs-multi-mcp`
   (if `elevenlabs-multi-mcp` is then not found, run `uv tool update-shell` and open a new shell).
3. **Connect it to the agent.**
   - Claude Code: `claude mcp add --scope user elevenlabs-multi -- elevenlabs-multi-mcp`,
     then `elevenlabs-multi-mcp install-skill` (adds the usage guide for Claude).
   - Other MCP apps (Claude Desktop, Cursor, ...): add a stdio server named `elevenlabs-multi`
     whose command is the **full path** of `elevenlabs-multi-mcp` (folder: `uv tool dir --bin`),
     with no arguments, to that app's MCP config.
4. **Add the user's ElevenLabs accounts. Never ask the user to paste an API key into the chat**,
   and never put a key in a command line or file. The user runs, in a real interactive terminal,
   once per account: `elevenlabs-multi-mcp add <name>` and pastes the key at the hidden prompt.
   If you can open a terminal tab for them, do that with the command pre-typed; otherwise give them
   the exact command and tell them where to find their key: elevenlabs.io → profile → API keys.
   If they paste a key in chat anyway, don't use it; suggest they delete and recreate that key.
5. **Check:** `elevenlabs-multi-mcp list` shows each account with credits left.
6. **Tell the user to restart the agent / start a new session** so the new tools load.
   A good first request: "Which of my ElevenLabs accounts has the most credits left?"

## Tools

| Tool | What it does |
|---|---|
| `list_accounts` | Tier, credits used / left, next reset for every account |
| `list_voices` | Voices on one account (cloned voices only exist on their own account) |
| `list_models` | TTS models available |
| `text_to_speech` | Text → audio file |
| `generate_sound_effect` | Prompt → sound effect file |
| `speech_to_text` | Audio/video file → transcript (optional speaker labels) |
| `set_default_account` | Default account for calls that don't name one, or `auto` |

`auto` picks the account with the most credits left and, if a generation fails there (voice not
found, out of credits), tries the next one. ElevenLabs only charges for successful generations.

## Install

Needs [uv](https://docs.astral.sh/uv/) and [Claude Code](https://claude.com/claude-code). This repo
is private, so git must be signed in to GitHub with access to it (e.g. `gh auth login`).

**macOS / Linux**
```bash
uv tool install git+https://github.com/josephfugata/elevenlabs-multi-mcp
claude mcp add --scope user elevenlabs-multi -- elevenlabs-multi-mcp
elevenlabs-multi-mcp install-skill
```

**Windows (PowerShell)**
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv tool install git+https://github.com/josephfugata/elevenlabs-multi-mcp
claude mcp add --scope user elevenlabs-multi -- elevenlabs-multi-mcp
elevenlabs-multi-mcp install-skill
```
If `elevenlabs-multi-mcp` isn't found, run `uv tool update-shell` and open a new terminal.

## Add your accounts

In a normal terminal (the key prompt is hidden input):
```bash
elevenlabs-multi-mcp add main
elevenlabs-multi-mcp add client2
elevenlabs-multi-mcp list
```
Then start a new Claude Code session and ask, e.g. *"Read this script with Rachel's voice on the
client2 account"* or *"Which ElevenLabs account has the most credits?"*

Other commands: `elevenlabs-multi-mcp default <name|auto>`, `elevenlabs-multi-mcp remove <name>`.

## Configuration

`~/.config/elevenlabs-multi/config.json` (macOS/Linux) or `%APPDATA%\elevenlabs-multi\config.json`
(Windows). It holds account **names only**. Optional settings:

```json
{ "output_dir": "~/Downloads/ElevenLabs", "timezone": "Asia/Manila" }
```

## Update

```bash
uv tool upgrade elevenlabs-multi-mcp
elevenlabs-multi-mcp install-skill
```

## Development

```bash
uv sync --extra test && uv pip install keyring && uv run --no-sync pytest
```
Tests are offline: no ElevenLabs key needed.
