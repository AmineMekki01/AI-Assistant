# JARVIS Desktop Backend

Python WebSocket server that connects to the OpenAI Realtime API and exposes tools (mail, calendar, music, memory, search) to the voice frontend.

---

## What You Need

- **macOS** (most tools are AppleScript-based)
- **Python 3.10+**
- **Homebrew** (for `portaudio`)
- **Docker** (optional, for Qdrant vector DB)
- An **OpenAI API key** - the only hard requirement

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
brew install portaudio
```

> `pyaudio` needs the `portaudio` C library. Skip this and audio playback will fail.

### 2. Configure environment

```bash
cp .env.example .env
```

Open `.env` and set at least:

```
OPENAI_API_KEY=sk-your-key-here
```

Everything else is optional. See [`.env.example`](.env.example) for the full list.

### Speaker verification

Speaker verification is optional. When enabled, the backend will preload the current speaker profile on startup so the first verification check is faster.

Configure these environment variables if you want to use it:

```bash
JARVIS_SPEAKER_VERIFICATION_ENABLED=true
JARVIS_SPEAKER_PROFILE_PATH=~/.jarvis/voice/speaker_profile.json
JARVIS_SPEAKER_VERIFICATION_THRESHOLD=0.35
JARVIS_SPEAKER_VERIFICATION_MODEL_NAME=speechbrain/spkrec-ecapa-voxceleb
```

Behavior notes:

- **Startup preload** - If a profile exists, JARVIS warms the verifier model and speaker embedding in the background at launch.
- **Profile updates** - Re-enrollment clears the cached embedding and reloads the new profile immediately.
- **Missing profile** - The app does not crash; it falls back to lazy loading and continues running normally.

### Voice activation flow

The voice layer now supports both wake-word and clap activation.

- **Wake word** - `Hey JARVIS` by default, configurable in Settings.
- **Clap trigger** - Optional secondary trigger that arms the same activation sequence.
- **Intro sound** - Point `voice.introSoundPath` or `JARVIS_ACTIVATION_SOUND_PATH` to a local audio file if you want a short intro sting before the greeting.
- **Greeting / status** - Configure the spoken greeting and whether JARVIS should read a short connection summary and the next calendar items after activation.

The intro sound is played locally on macOS with `afplay`, so use a file that exists on your machine.

### 3. Start Qdrant (optional)

Qdrant powers the Obsidian knowledge base and long-term memory. You can skip it - JARVIS falls back to a local JSON file for memory.

```bash
# from the repo root (AI-Assistant/)
docker compose -f infra/compose.yaml up -d
```

Data lives in the `jarvis-infra_qdrant-storage` volume and survives restarts. Stop with `docker compose -f infra/compose.yaml down` (add `-v` only if you want to wipe the data).

Verify: `curl http://localhost:6335/collections`

### 4. Connect MCP servers (optional)

Any [MCP server](https://github.com/modelcontextprotocol/servers) (Notion, GitHub, Slack, Home Assistant, filesystem, ...) can be plugged in without code. Create `~/.jarvis/mcp.json` using the same `mcpServers` format as the servers' own docs:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/you/Documents"]
    },
    "remote": {
      "url": "https://example.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" },
      "tools": ["search", "get_page"]
    }
  }
}
```

- `tools` (optional) keeps only the listed tools; use it for servers with dozens of tools.
- `"disabled": true` turns a server off without deleting it.
- Tools appear as `mcp_<server>_<tool>`. JARVIS asks before anything that creates, sends, edits or deletes.
- Restart `./run.sh`; you should see `🔌 MCP: 1/1 server(s) connected, N tool(s)`. A server that fails to start is logged and skipped.

---

## Run

```bash
./run.sh
```

You should see:

```
🤖 J.A.R.V.I.S. WebSocket Edition
==================================
✅ Loaded .env from ...
🌐 Starting WebSocket bridge on ws://localhost:8000
...
🔌 Connected to OpenAI Realtime API
🛠️  Tools registered: 35
⏰ Reminder loop started
📅 Calendar alerts on (10 min before events)
```

Output is also saved to `~/.jarvis/last_run.log`.

- **WebSocket** (frontend): `ws://localhost:8000/ws`
- **HTTP API** (settings & probes): `http://localhost:8001`

Then start the frontend in another terminal:

```bash
cd ../jarvis-ui && npm install && npm run dev
```

Open http://localhost:5175, then say "Hey JARVIS" (or clap).

---

## Testing

### Health check
```bash
curl http://localhost:8001/api/health
```
Expected: `{"status":"ok"}`

### Qdrant
```bash
curl http://localhost:8001/api/qdrant/status
curl -X POST http://localhost:8001/api/qdrant/test
```

### Obsidian sync (if vault path is set)
```bash
curl -X POST http://localhost:8001/api/obsidian/sync
```

### Apple Calendar
```bash
curl http://localhost:8001/api/apple_calendar/status
curl -X POST http://localhost:8001/api/apple_calendar/test
```

---

## Architecture

One brain, one voice. The Realtime API is used only to hear and to speak; every
decision is made by the orchestrator.

```
 mic ─▶ voice_listener ──(wake word / clap, Silero VAD)──▶ audio streamed to Realtime
                                                           │ semantic turn end
                                                           ▼
                                   speaker verification ─▶ Whisper transcript
                                                           │
                                                           ▼
 ┌──────────────┐  WS   ┌──────────────────┐     ┌──────────────────────────┐
 │  React UI    │◀─────▶│ main.py          │────▶│ Orchestrator (chat LLM)  │
 │  (jarvis-ui) │       │ WebSocketBridge  │     │  tool loop, streaming    │
 └──────────────┘       │ + HTTP API       │     └────────────┬─────────────┘
                        └──────────────────┘                  │ REGISTRY.call
                                 ▲                            ▼
                    sentences    │           tools · actions · agents · MCP servers
                    as they come │
                        Realtime "speak" (verbatim, one voice) ─▶ speakers
```

Turn-taking: JARVIS never talks over you. A follow-up said before it starts
answering is merged into the same request ("remind me" ... "to call my mom").

Background loops (in `main.py`): reminders (10 s), calendar alerts (60 s),
conversation summaries (after 10 min idle), local-memory sync (startup), MCP servers.

## Tool surface (what the orchestrator can call)

| Tools | Does |
|------|------|
| `mail_list`, `mail_search`, `mail_send` | Gmail + Zimbra. `mail_send` shows an editable draft card first. |
| `calendar_list`, `calendar_create` | Google + Apple Calendar. Same preview-then-confirm. |
| `reminder_create`, `reminder_list`, `reminder_cancel`, `reminder_snooze` | Spoken reminders and timers (`~/.jarvis/reminders.db`). |
| `contacts_search` | macOS Contacts by name or nickname. |
| `shortcuts_list`, `shortcuts_run` | Apple Shortcuts (HomeKit, Focus, Notes, Messages...). Needs a spoken yes. |
| `files_search`, `files_read` | Spotlight search + read text files in your home folder (hidden files blocked). |
| `screen_describe`, `clipboard_get`, `clipboard_set` | "What's on my screen", clipboard. |
| `computer_play_music`, `music_library_search`, `computer_music_control`, `computer_set_volume` | Apple Music. |
| `computer_open_app`, `computer_open_url` | Open apps and links. |
| `knowledge_ask`, `knowledge_search`, `knowledge_list` | RAG over the Obsidian vault (Qdrant). |
| `memory_remember`, `memory_recall` | Durable facts. Facts said in passing are also saved automatically after each turn. |
| `web_search` | Tavily. |
| `get_time`, `get_date` | Clock. |
| `delegate_to_briefing`, `delegate_to_research`, `delegate_to_workspace` | Sub-agents for multi-step jobs. |
| `mcp_<server>_<tool>` | Anything from `~/.jarvis/mcp.json`. Needs a spoken yes unless the tool is read-only. |

Tools marked "needs a spoken yes" are enforced in code: the first call only
returns a preview, and the call runs only if repeated in your next turn.

## Project layout

```
jarvis_desktop/
├── main.py                     # entry point: app wiring, turns, speech, background loops
├── run.sh
├── app/
│   ├── core/
│   │   ├── voice_listener.py   # mic loop: wake word, clap, Silero VAD, turn end
│   │   ├── realtime_session.py # Realtime client (hear + speak) + JARVIS persona
│   │   ├── websocket_bridge.py # frontend WS + HTTP API
│   │   ├── speaker_verification.py
│   │   ├── shell.py            # subprocess / osascript helper
│   │   ├── music_state.py, config.py, logging.py
│   ├── runtime/
│   │   ├── orchestrator.py     # the reasoning core (tool loop, streaming, confirm step)
│   │   ├── registry.py         # tool registry + @tool/@action/@agent decorators
│   │   ├── agent_base.py       # sub-agent base class
│   │   └── mcp_client.py       # MCP servers -> registry
│   ├── agents/                 # briefing, startup_briefing, research, workspace
│   ├── actions/                # mail, calendar, music_play (multi-source)
│   ├── tools/                  # reminders, contacts, shortcuts, files, screen, memory, knowledge, ...
│   ├── memory/                 # extractor (auto facts), retrieval, sessions (summaries)
│   └── services/               # gmail, gcal, apple_calendar, zimbra, itunes, google_auth
├── tests/                      # pytest; run: python -m pytest -q
├── requirements.txt
└── .env.example
```

## macOS Permissions

Grant access in **System Settings → Privacy & Security** to the app that runs
`./run.sh` (Terminal, iTerm, VS Code...):

| Feature | Permission |
|---------|-----------|
| Voice | *Microphone* |
| Apple Calendar | *Calendars* |
| Contacts lookup | *Contacts* |
| Music, Calendar, Contacts via AppleScript | *Automation* (prompted per app) |
| `screen_describe` | *Screen Recording* |

macOS asks the first time each one is used; restart `./run.sh` after allowing Screen Recording.

---

## HTTP API Reference

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/health` | Liveness probe |
| GET/POST | `/api/settings/load` \| `/save` | Settings UI persistence |
| POST | `/api/qdrant/test`, GET `/api/qdrant/status` | Qdrant health |
| POST | `/api/obsidian/sync`, GET `/api/obsidian/status` | Vault ingestion |
| GET | `/api/speaker/profile/status` | Speaker profile status and cache summary |
| POST | `/api/speaker/profile/enroll` | Enroll or replace the speaker profile |
| DELETE | `/api/speaker/profile` | Clear the persisted speaker profile |
| GET | `/api/google/status` | Google OAuth state |
| POST | `/api/zimbra/test`, GET `/api/zimbra/status` | IMAP/SMTP login |
| POST | `/api/apple_calendar/test`, GET `/api/apple_calendar/status`, `/calendars` | macOS Calendar probe |
| GET | `/auth/callback` | Google OAuth redirect |
