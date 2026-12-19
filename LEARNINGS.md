# Learnings

Lessons from building and running this project. Add one when something surprised us.

- **Measure with `footprint <pid>`, not RSS.** On macOS, idle processes get compressed or swapped,
  so `ps` RSS showed ~1 MB per server while `footprint` showed 55–104 MB.
- **An MCP server lives as long as its Claude session.** Each session starts its own copy, so idle
  memory is multiplied by the number of open sessions. Idle cost matters more than per-call cost.
- **ElevenLabs publishes its full API description** at `https://api.elevenlabs.io/openapi.json`
  (~3 MB, ~420 KB gzipped). It sends no ETag or Last-Modified, and refuses HEAD with 405, so
  changes are detected by a sha256 of the content. Operation ids are unique (611 of 611 on
  Dec 20 2026).
- **Parsing the 3 MB description costs tens of MB in Python**, and Python rarely hands that memory
  back. So the refresh runs in a child process, and the server reads a line-per-operation index.
- **uv's standalone Python verifies HTTPS fine on macOS** with plain `urllib` (it uses
  `/etc/ssl/cert.pem`), so `certifi`/`truststore` aren't needed there.
- **A naive keyword search ranks "text to speech" and "speech to text" the same.** A bonus for the
  words in order fixed it.
- **Don't retry other accounts on 400/422.** A malformed request fails the same on every account.
- **In zsh, `E="uv run x"; $E` doesn't split into words.** Use a full path or a function instead.
- **After `uv tool install --force`, sessions that are already running still use the old process.**
  If that process imports a package lazily and the package was removed, its next call fails.
  Reconnect the server (`/mcp`) or start a new session after upgrading.
- **On Windows, a child process started while another thread reads the server's stdin pipe hangs**
  (it inherits that handle). Start every child process with `stdin=subprocess.DEVNULL`.
  Found by CI on Sun Dec 20 2026: the daily refresh timed out only when run inside the server.
- **The file type for `.wav` depends on the OS:** `audio/x-wav` on macOS, `audio/wav` on Windows.
