# instagram-agent-lite

An MCP server that turns an Instagram reel link into context Claude can use. Paste
`https://www.instagram.com/reel/DgX7xuCx4P6/?lqvp=...` and Claude gets:

| What | How |
|---|---|
| Metadata: creator, posted date, likes, comment count, duration, resolution | yt-dlp |
| Caption, hashtags, mentions | yt-dlp + parsing |
| Comments (author, likes, replies, date), sorted by top or recent | yt-dlp / Instagram web API |
| Spoken transcript with timestamps (Hindi/Hinglish comes out as readable romanized text) | local faster-whisper |
| Key frames as images (shot-change aware) | ffmpeg |
| Whole video as time-stamped storyboard sheets, about 1 frame/sec, each with its transcript lines | ffmpeg |
| Any exact moment in full 1080p (to read code or text on screen) | ffmpeg |
| The MP4 file: path or download URL, resource link, optional embedded bytes | yt-dlp + ffmpeg |
| With an Instagram login: plays, audio track, location, tagged users, collabs, all comments | Instagram web API |

It runs in two modes:

- **Local (stdio):** Claude Code or Claude Desktop starts it on your machine. No login, no network service.
- **Hosted (HTTP):** one server for your team, with a **login page**, a dashboard, **never-expiring API tokens**
  and built-in **OAuth**, so claude.ai and Claude Desktop custom connectors work too. Users, sessions and tokens
  live in a JSON document database ([TinyDB](https://tinydb.readthedocs.io)) at `data/db.json`.

**No `.env` and no keys are required in either mode.** Every setting has a default (see [Configuration](#configuration)).

---

## Tools

| Tool | Use it for |
|---|---|
| `analyze_reel(url)` | **Start here.** One call returns metadata, caption, transcript, top comments, cover, 8 key frames and the MP4. |
| `watch_reel(url, fps=1)` | The whole video as storyboard sheets (4×3 grids), each with the transcript spoken during it. |
| `get_reel_frames(url, timestamps=[…], width=1080)` | Zoom into exact moments, e.g. to read on-screen code. Also `count`, `mode`, `start`/`end`, `grid`. |
| `get_reel_comments(url, limit, sort)` | More comments (`top` or `recent`). |
| `get_reel_info(url)` | Metadata and comments only, with no video download (fast). |
| `get_reel_video(url, embed=False)` | The MP4 (path or URL plus resource link; `embed=True` adds the base64 bytes, up to 20 MB). |
| `transcribe_reel(url, model, language)` | Transcript only. |
| `check_setup()` | Mode, ffmpeg, Whisper, Instagram login and cache status. |

> Claude models read text and images, not video. So the video reaches Claude as frames plus transcript
> (`watch_reel`, `get_reel_frames`). The MP4 is also returned as a file for tools that can use it.

---

## 1. Local mode (your machine)

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), and ffmpeg on PATH
(`winget install Gyan.FFmpeg` / `brew install ffmpeg` / `apt install ffmpeg`).

```bash
git clone https://github.com/sujal-tangde/instagram-agent-lite.git
cd instagram-agent-lite
uv sync --extra transcribe            # drop --extra transcribe to skip Whisper
```

- **Claude Code, inside this folder:** `.mcp.json` registers the server as `instagram`. Approve it when asked,
  then paste a reel link or run `/reel <url> [question]`.
- **Claude Code, in every project:**
  `claude mcp add instagram --scope user -- uv --directory /path/to/instagram-agent-lite run --extra transcribe instagram-agent`
- **Claude Desktop:** in `claude_desktop_config.json`:
  ```json
  { "mcpServers": { "instagram": { "command": "uv",
      "args": ["--directory", "/path/to/instagram-agent-lite", "run", "--extra", "transcribe", "instagram-agent"] } } }
  ```

## 2. Hosted mode (deploy for a team)

```bash
uv run --extra transcribe instagram-agent --transport http          # http://127.0.0.1:8000
```

### First run
1. The server prints a **one-time setup code** in its logs (also saved to `data/SETUP_CODE.txt`).
2. Open `https://<your-server>/signup` and enter the code. That account becomes the **admin**.
3. On the dashboard, either create teammates' accounts or turn on public sign-up.
4. Optional, but recommended on cloud hosts: under **Admin → Instagram login**, upload a `cookies.txt` from
   a browser logged in to instagram.com (ideally a secondary account). Instagram blocks most logged-out
   requests from datacenter IPs.

### Connecting Claude to a hosted server
| Client | How |
|---|---|
| **claude.ai / Claude Desktop** | Settings → Connectors → *Add custom connector* → `https://<your-server>/mcp`. You're sent to the login page to approve. Access never expires; disconnect it from the dashboard. |
| **Claude Code** | Dashboard → *Create token*, then `claude mcp add --transport http instagram https://<your-server>/mcp --header "Authorization: Bearer <token>"` |
| **Anything else** | Streamable HTTP MCP at `/mcp` with `Authorization: Bearer <token>`. |

### Deploy on a server with pm2 (no Docker)

On the server (Linux, about 1 vCPU and 1–2 GB RAM):

```bash
# prerequisites: git, ffmpeg, uv, node + pm2
sudo apt install -y ffmpeg
curl -LsSf https://astral.sh/uv/install.sh | sh
npm install -g pm2

git clone https://github.com/sujal-tangde/instagram-agent-lite.git
cd instagram-agent-lite
uv sync --extra transcribe                 # first run also downloads Python 3.12 if needed

pm2 start ecosystem.config.js              # listens on 127.0.0.1:8000
pm2 logs instagram-agent --lines 50        # shows the one-time admin setup code
pm2 save && pm2 startup                    # start again on reboot
```

Put HTTPS in front (Caddy shown; nginx works too):

```
# /etc/caddy/Caddyfile
agent.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Then set `IG_PUBLIC_URL: "https://agent.example.com"` in `ecosystem.config.js` and run
`pm2 restart instagram-agent --update-env`. That value is only needed for claude.ai / Claude Desktop
connectors (OAuth); Claude Code with an API token works without it.

**Update:** `git pull && uv sync --extra transcribe && pm2 restart instagram-agent`

All state lives in `data/` (auth DB, uploaded cookies) and `downloads/` (cached reels, removed after 72 h),
inside the project folder. Back up `data/`.

**No server? Run it on your PC with a tunnel:** run the same pm2 command, then
`cloudflared tunnel --url http://localhost:8000` and put the tunnel URL in `IG_PUBLIC_URL`. Your home IP is
blocked by Instagram less often than cloud IPs.

### How auth works
- **Accounts:** username + password (scrypt-hashed). The first account is created with the setup code and
  becomes admin. After that, sign-up is **closed** until an admin opens it, or the admin creates users.
- **Web sessions:** an HttpOnly cookie (SameSite=Lax, `Secure` over HTTPS) that never expires. It ends on logout,
  password change (other sessions), disabling the user, or deleting the user. Every form is CSRF-protected.
- **API tokens** (`iga_…`): created on the dashboard, shown once, **never expire**, revocable anytime.
- **OAuth 2.1** for connectors: dynamic client registration, PKCE (S256), a consent screen, single-use codes.
  Access and refresh tokens **never expire** (no `expires_in`). A refresh rotates the pair; disconnecting revokes both.
- **Storage:** only SHA-256 hashes of sessions, tokens and codes are kept in `db.json`, so a leaked DB can't be replayed.
- **Brute force:** 10 failed logins per IP per 15 minutes.
- Pages send `X-Frame-Options: DENY`, a CSP and `Referrer-Policy: no-referrer`. Cached files at `/files/...`
  require a token or session, and path traversal is blocked.

Endpoints: `/` · `/login` · `/signup` · `/dashboard` · `/oauth/consent` · `/mcp` · `/files/<shortcode>/<file>` ·
`/health` · OAuth: `/authorize` `/token` `/register` `/revoke` `/.well-known/oauth-authorization-server`
`/.well-known/oauth-protected-resource/mcp`

---

## Configuration

Everything is optional; see `.env.example`.

| Env var | Default | Meaning |
|---|---|---|
| `IG_PUBLIC_URL` | `http://localhost:<port>` (auto-detected on Render/Railway/Fly/Koyeb) | Public HTTPS URL. Needed for OAuth connectors behind your own domain. |
| `PORT` / `IG_HOST` | `8000` / `127.0.0.1` (`0.0.0.0` when `PORT` is set) | Bind address |
| `IG_STATE_DIR` | `./data` | Auth DB, setup code, uploaded cookies |
| `IG_AGENT_DATA_DIR` | `./downloads` | Cached reels |
| `IG_CACHE_MAX_AGE_HOURS` | `72` | Hosted-mode cache cleanup (0 = keep forever) |
| `IG_STATELESS_HTTP` | `false` | Set `true` for multi-replica or serverless hosts |
| `IG_COOKIES_FILE` / `IG_COOKIES_FROM_BROWSER` | none | Instagram login via env (local mode); hosted admins can upload instead |
| `IG_WHISPER_MODEL` | `base` | `tiny` … `large-v3`. On a CPU, larger models take minutes. |
| `IG_WHISPER_LANGUAGE` | auto | Force e.g. `en`, `hi` |
| `IG_WHISPER_DEVICE` / `IG_WHISPER_COMPUTE` | `auto` / `int8` | `cuda` / `float16` on an NVIDIA GPU |
| `IG_INFO_TTL_SECONDS` | `3600` | How long cached metadata and comments are reused |

## Project layout

```
instagram_agent/
  core.py     download, metadata, comments, frames, storyboard, transcription, cache
  tools.py    the MCP tools (shared by both modes)
  server.py   CLI entry point: stdio or http
  db.py       TinyDB JSON database: users, sessions, tokens, OAuth state
  oauth.py    OAuth 2.1 authorization server (never-expiring tokens)
  web.py      login/sign-up, dashboard, admin, consent page, file downloads
ecosystem.config.js (pm2) · .env.example
```

## Limits and notes
- Public reels work without an Instagram login. Private reels need a session that follows the account.
- Logged out, you get about 12 preview comments. With a login, comments are paginated up to the `limit` you ask for.
- Carousels: the video tools use the first video item. Image-only posts aren't supported.
- Transcripts come from automatic speech recognition. Tech terms can come out phonetic ("cash" for "cache"),
  so check them against the caption and frames.
- Instagram changes its site often. If extraction breaks: `uv lock --upgrade-package yt-dlp`, then redeploy.
- Only download content you have the right to use, and respect Instagram's terms and creators' rights.
