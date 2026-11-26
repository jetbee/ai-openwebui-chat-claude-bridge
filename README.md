# ai-openwebui-chat-claude-bridge

[日本語版はこちら / Japanese version](README.ja.md)

A relay server that lets [Open WebUI](https://github.com/open-webui/open-webui) talk to a **long-running Claude Code process** instead of spawning a one-shot `claude -p` call per request.

- Open WebUI sees it as a normal OpenAI-compatible model.
- Internally, each Open WebUI chat (identified by the `X-OpenWebUI-Chat-Id` header) is mapped to its own Claude Code session, kept alive with `--input-format stream-json`. This means the conversation, background tool calls, permission prompts, and subagents all persist between turns instead of being thrown away after every reply.
- Permission prompts (file writes, shell commands, etc.) are surfaced back into the chat as plain text questions ("yes"/"no"), so you can approve or deny tool use from inside Open WebUI itself. For tools that don't have a plain `command`/`file_path`/`description` to show (most MCP tools), the raw input is pretty-printed JSON instead of a single unreadable line; `AskUserQuestion` confirmations specifically are rendered as the actual question text and option list, not JSON at all.
- Image attachments in a chat message are forwarded to Claude Code as real image content (converted from Open WebUI's `image_url`/base64-data-URI format), not silently dropped.

This is a personal/small-team tool, not a polished product. It is meant to be read, forked, and adapted — not installed as a black box.

---

## 1. Architecture

```
Browser -> Open WebUI
               |  OpenAI-compatible API + header X-OpenWebUI-Chat-Id
               v
        relay.py (this repo)
               |  maps chat id <-> Claude Code session
               v
        claude.exe (kept alive, stream-json) x up to N sessions
```

| Item | Value |
|---|---|
| Model ID shown in Open WebUI | `claude-code-relay` (configurable) |
| Claude Code binary | wherever `claude`/`claude.exe` is installed for your user |
| Python | 3.11+, standard library only (no dependencies to install) |
| Working directory | configurable (`workdir` in config, default `~/work`) |

### Files

| File | Purpose |
|---|---|
| `relay.py` | the relay itself |
| `config.json` | your local configuration (gitignored — copy `config.json.example`) |
| `sessions.json` | session registry (chat id <-> Claude Code session id, survives restarts) — runtime state, gitignored |
| `relay.log` | relay log (startup, session spawn/exit, shell commands run via `!!`) — runtime state, gitignored |
| `claude-sN.err` | stderr of session `sN`'s Claude Code process — runtime state, gitignored |

---

## 2. Setup

1. Install Python 3.11+ and the [Claude Code CLI](https://docs.claude.com/en/docs/claude-code), and make sure `claude` works from a normal shell.
2. Clone this repo.
3. Copy `config.json.example` to `config.json` and edit it:
   - `bind`: the address to listen on. The default (`127.0.0.1`) is safe but only reachable from the same machine. If you want to reach it from elsewhere (another device on your LAN, a [Tailscale](https://tailscale.com/) tailnet, etc.), set this to that interface's address — **do not bind `0.0.0.0` on an untrusted network**, the only thing protecting this relay is the API key.
   - `api_key`: any long random string. This is the bearer token Open WebUI (and anyone else) must send to use the relay.
   - `memory_root` / `project_root`: see [section 5](#5-memory-and-projects).
4. Run it: `python relay.py` (or see [section 3](#3-running-as-a-background-service-windows) for running it unattended).
5. In Open WebUI: **Admin Settings -> Connections -> OpenAI API**, add a connection with:
   - URL: `http://<bind-address>:8766/v1`
   - API key: the one you put in `config.json`
   - Model: `claude-code-relay` (or whatever you set `model_id` to)
6. Also set `ENABLE_FORWARD_USER_INFO_HEADERS=true` on your Open WebUI instance. Without it, Open WebUI won't send the chat id header, and the relay falls back to hashing the first message (works, but breaks if you edit your first message).

### Recommended Open WebUI settings

- Turn off native tool calling for this model. Claude Code uses its own tools; Open WebUI's `tools` payload is ignored by the relay anyway.
- Background title-generation requests (Open WebUI sends these as `### Task:` prompts) are detected and answered with a single cheap `haiku` call, without spinning up a full session.

---

## 3. Running as a background service (Windows)

The included scripts assume Windows + Task Scheduler, since that's what this was built against. The pattern (run at logon, in the logged-on user's own session, with `RunLevel Highest`) exists for a specific reason: if the task runs with a *limited* token instead, any tool call that needs elevation will pop a UAC consent prompt on the **secure desktop** — which nothing can click if the session is disconnected (e.g. over RDP). Running at `RunLevel Highest` under your own logged-on session avoids that trap entirely, at the cost of Claude Code effectively running with your full admin rights. Decide if that tradeoff is acceptable for your environment.

- `register-task.ps1` — one-time setup, registers a scheduled task named `ClaudeRelay` (edit the `$TaskName`/`$UserName` parameters if you want something else) that runs `start-relay.ps1` at logon.
- `start-relay.ps1` — the actual launch command (`pythonw -I relay.py --memory-root ... --project-root ...`). Edit the hardcoded `pythonw`/python paths if they aren't the ones on your `PATH`.
- `relay-status.ps1` — prints `BUSY` (a Claude Code process has a live non-shell descendant, e.g. an installer or build, or the log was written in the last 25s) or `IDLE`. Use this before restarting.
- `restart-relay.ps1` — stops the relay (and kills `claude.exe` **with its children**, via `taskkill /T /F` — plain `Stop-Process` would orphan subprocesses) and restarts it from the scheduled task. Refuses if `relay-status.ps1` says `BUSY`, unless you pass `-Force`.
- `check-orphans.ps1` — lists `claude.exe` processes whose parent process is no longer alive (a sign something didn't shut down cleanly).
- `memory-usage.ps1` — rough per-session-tree memory usage, if you're tuning `max_sessions` for a memory-constrained machine.
- `check-elevation.ps1` / `check-uac-policy.ps1` — diagnostics for the UAC situation described above.
- `clear-stuck-uac.ps1` — kills any stuck `consent.exe` (UAC prompt) processes. Useful if you forgot the `RunLevel Highest` setting and prompts piled up on a disconnected session.

**Do not sign out of Windows** if you're using RDP to manage the machine — only disconnect. Signing out ends the logon session the task runs in, which kills the relay. A disconnected (not signed-out) session keeps running.

---

## 4. Chat commands

Type these as a plain message in the Open WebUI chat connected to this model. None of these start a Claude Code session by themselves (no cost), except a normal message.

| Input | Action |
|---|---|
| normal message | sent to this chat's session; starts Claude Code on the first message |
| `!help` | command list and current config |
| `!name NAME` | names this chat's session. The name becomes the Claude Code `--name` and determines its memory folder (`<memory-root>/NAME`) — using the same name from a different chat (or even a different machine, if memory is on shared storage) resumes the same memory. Refuses if another live session already has that name. `!name` alone shows the current name |
| `!project NAME` | sets the current project folder (`<project-root>/NAME`; creates `README.md`, `tasks.md`, `log/` if missing). `!project` alone shows it, `!projects` lists all |
| `!list` / `!list-all` | running/stopped sessions (`!list-all` includes ended ones) |
| `!end` / `!end sN` | end this chat's session, or a specific one by number |
| `!resume sN` | attach this chat to session `sN` |
| `!wake sN` | start session `sN`'s process without attaching it to this chat — useful so another session can message it via Claude Code's own cross-session messaging, without waiting for a human to send it a normal chat message first |
| `!wake` (no number) | start the most-recently-active stopped sessions, up to `max_sessions` |
| `!new` | start a fresh session for this chat |
| `!mcp` / `!mcp reconnect [name]` | MCP connector status / reconnect |
| `!restart` | restart this chat's Claude Code process only (not the relay), resuming the same conversation |
| `!model NAME` | override which model this chat's Claude Code process uses (e.g. `opus`, `sonnet` — aliases always resolve to the latest version). `!model` alone shows the current value plus the alias list; `!model default` clears the override back to the global `claude_model` config. Pinning an exact version string (rather than an alias) requires asking the session itself for its precise model ID first. Takes effect on the next message (restarts the process, same as `!name`/`!project`) |
| `!verbose full\|brief\|quiet` | how much tool-call progress to show (in Open WebUI's collapsible "reasoning" section) |
| `!/xxx` | forward `/xxx` to Claude Code (e.g. `!/context`) |
| `!!command` | run a PowerShell command directly on the host, bypassing Claude Code entirely. The command and its output are shown in the chat **and** prepended to the next real message, so Claude knows what you ran. Gated by `allow_shell` in config — **anyone holding the API key can run arbitrary commands on the host if this is on**. Off by default. |

---

## 5. Memory and projects

- A **named** session (via `!name`) gets `--add-dir <memory-root> <project-root>` and a system prompt telling it where its memory folder is, to read `MEMORY.md` on startup, and to keep that file as an index (one line per topic, details in separate files) rather than one giant growing log.
- **Unnamed** sessions have no memory folder. The relay's system prompt nudges them to suggest `!name` to the user if persistence seems useful.
- Writes inside a session's own memory folder or the current project folder are auto-approved (no permission prompt). Everything else still asks.
- If you point `memory_root`/`project_root` at syncable storage (Dropbox, OneDrive, a shared drive...), the same named session can resume its memory from a different machine — but the relay only prevents *duplicate* names on the *same* machine; running the same name from two machines at once will race and produce sync conflicts.

### A note on "projects" as a convention, not an enforced structure

The relay creates the project folder and its skeleton files when you run `!project NAME`, but nothing *forces* an agent to actually use it for a given piece of work. In practice, this needs an explicit convention written down somewhere the agent reads at startup (your `rules.md`, if you use the shared-rules mechanism below) — something like *"if a task turns into an ongoing piece of work, check whether it should become a project, and if so, ask the user before creating one."* Without that nudge, agents will just work ad hoc in the chat and never create a project folder even for substantial work — it's not something the relay can enforce by itself, since it only acts on the chat command, not on the agent's judgment about when the command is warranted.

### Shared rules across sessions

If `<memory-root>/rules.md` exists, every session's startup prompt points at it ("read this, it has rules shared across all agents"). This is a convenient place to put cross-cutting conventions (the project one above, coding style, who to report to, etc.) — but it's just a text file the agent is told to read, not something the relay enforces. If you adopt this pattern, keep it dated and actually maintained: a stale rules file that nobody has touched in months is worse than none, because agents will trust it as current.

---

## 6. Advanced: a second instance for safe self-maintenance

Since this relay's own `relay.py` is the thing driving your Claude Code sessions, editing it from inside one of those sessions is a bit like sawing off the branch you're sitting on — if you break the syntax and restart, you cut off the session that was fixing it.

The pattern used here: run **two independent instances** of the relay — a "production" one (the one real work happens in) and a "maintenance" one (a frozen, known-good copy, used only by whichever session is responsible for editing `relay.py`). The maintenance session always runs on its own copy, so restarting or even temporarily breaking the production instance never affects the conversation that's doing the fixing. Concretely:

- Two separate folders (e.g. `claude-relay` and `claude-relay-maint`), two separate ports, two separate `sessions.json`/`relay.log`.
- The maintenance copy is a frozen snapshot (e.g. `git show <a-known-good-tag>:relay.py`) of the production code, not a live symlink — so breaking production code doesn't also break the one tool you'd use to fix it.
- A maintenance session edits the **production** folder's `relay.py`, checks `relay-status.ps1` on *production* before restarting it (never restart while BUSY), and only updates its own frozen copy (and restarts itself) once the fix is confirmed working in production.
- Restarting your *own* instance from inside itself is unsafe (you'd cut yourself off mid-restart); `request-maint-restart.ps1` instead kicks off a *separate* scheduled task that does the actual stop/start, so the request returns immediately and the restart happens from outside the process tree being restarted.

Scripts for this pattern: `register-maint-task.ps1`, `restart-maint.ps1`, `request-maint-restart.ps1`, `update-maint.ps1`. See the comments in each — they're meant to be read, not just run.

---

## 7. Configuration (`config.json`)

Only keys present in `config.json` override the defaults below.

| Key | Default | Meaning |
|---|---|---|
| `bind` | `127.0.0.1` | listen address |
| `port` | `8766` | listen port |
| `max_sessions` | `5` | how many Claude Code processes may run at once; beyond this, the least-recently-used idle one is evicted (sessions with a live child process, e.g. a running installer, are never evicted) |
| `idle_minutes` | `0` (never) | stop an unused session's process after this many idle minutes (it resumes on the next message) |
| `perm_timeout` | `600` | seconds before an unanswered permission prompt is auto-denied |
| `turn_timeout` | `1800` | max seconds for a single turn before giving up |
| `model_id` | `claude-code-relay` | the model ID shown to Open WebUI |
| `claude_model` | unset | passed as `--model` to Claude Code (e.g. `sonnet`); unset uses Claude Code's own default |
| `mcp_autoreconnect` | `true` | after spawn, check MCP connector status twice (20s, 40s in) and reconnect anything stuck |
| `allow_shell` | `false` | whether `!!command` is allowed |
| `shell_timeout` | `60` | seconds before a `!!` command times out |
| `memory_root` | `~/agent-memory` | parent folder for per-session memory (see section 5) |
| `project_root` | `~/agent-project` | parent folder for projects (see section 5) |
| `workdir` | `~/work` | working directory for spawned Claude Code processes |
| `claude` | `~/.local/bin/claude.exe` | path to the Claude Code binary |
| `api_key` | — | the bearer token clients must send. Can also be supplied via `api_key_file` (a separate JSON file with `{"api_key": "..."}`) if you want to share one key file across multiple tools |
| `owui_base_url` | unset | Open WebUI's own URL (e.g. `http://your-host:3000`), used by `push_to_chat` (section 8a) |
| `owui_api_key` | unset | an Open WebUI **personal** API key (Settings → Account → API Keys in Open WebUI), separate from this relay's own `api_key`. Required by `push_to_chat` |

Changing `config.json` requires a restart to take effect.

---

## 7a. Proactively pushing into a chat (`push_to_chat`)

Normally, anything that finishes after a turn has already ended (a background shell command, a subagent, a peer message — see section 10) only shows up when the *next* real message triggers a new turn (prefixed `【previous output】`/similar). If `owui_base_url` and `owui_api_key` are set, the relay can instead push it proactively:

- It calls Open WebUI's own `POST /api/chat/completions` for that chat, with `chat_id` + a fresh `session_id`. Open WebUI treats this as a request to run in the background: it returns immediately (`{"status": true, "task_ids": [...]}`), generates the reply asynchronously (by calling back into this relay's own `/v1/chat/completions`, as usual), and pushes the result to any of that user's open browser tabs over its own Socket.IO connection — no new relay-side push/socket code needed.
- Getting this right requires more than just `chat_id`: you first `GET /api/v1/chats/{chat_id}` to read the current `history.currentId`, then include a `user_message` object (`id`/`parentId`/`childrenIds`) in the POST body. Omitting it gets a `409 Conflict` from Open WebUI.
- Two callers use this: `janitor()` (the relay's periodic housekeeping loop, for ordinary background output — it only acts on a session once it can acquire that session's turn-lock without blocking, so it never races a real in-progress turn) and peer message delivery (section 10).
- **Known caveat, not a bug**: this works by submitting a new message with `role: "user"` to trigger Open WebUI's completion flow — there is no Open WebUI API for a bot/model to post unprompted without that attribution. So the pushed trigger text displays in the chat UI as if you had typed it yourself. Word it so that's obviously not the case (e.g. a bracketed `【...】` prefix), and don't rely on this when the message absolutely must not look user-authored — for that, see `ai-openwebui-bot-claude-bridge`, the companion project that posts into an Open WebUI *channel* instead (a genuinely bot-authored, publish/subscribe-style surface, not a request/response chat completion).
- If it's not configured, or the call fails for any reason (Open WebUI unreachable, bad key, stale `chat_id`), the relay logs it and silently falls back to the old behavior — never an error shown to the user, never retried aggressively.

---

## 8. Security notes

- The only thing protecting this relay is the API key — anyone who has it can talk to Claude Code as you, and (if `allow_shell` is on) run arbitrary commands on the host.
- Don't bind to `0.0.0.0` or any address reachable by people you don't trust with that level of access.
- The relay doesn't log conversation content to `relay.log` — only operational events (startup, spawn/exit, shell commands run via `!!`). Claude Code's own conversation history lives wherever Claude Code stores it (`~/.claude/projects/` on a typical install).

---

## 9. Known limitations

- If a background tool call (something Claude Code kept running after a turn ended) finishes and a new message arrives at the same time, the two replies can interleave oddly in the chat.
- Editing and regenerating an earlier message in Open WebUI doesn't rewind Claude Code's own conversation — only the latest message is actually sent.
- Switching models mid-chat in Open WebUI isn't visible to Claude Code.
- Pushing into an already-open chat (section 7a) always shows up as if you'd typed it — Open WebUI has no concept of an unprompted, bot-authored message in a regular chat (only in its separate "channels" feature; see `ai-openwebui-bot-claude-bridge`).

## 10. Messaging between machines ("peers")

Several relays (for example one on Windows and others on Ubuntu) can pass messages between the Claude Code agents they run. This does not use Claude's Remote Control; the relays deliver the messages themselves.

- Run a relay on each machine and give them **the same `api_key`**. In each `config.json`, set `machine` (this machine's name) and `peers` (the other machines' relay URLs):

  ```json
  "machine": "sf7",
  "peers": { "dgx": "http://100.x.x.x:8766", "p50": "http://100.y.y.y:8766" }
  ```
- An agent sends with `python peer_send.py <machine> <session-name> '<text>'` (the relay tells each agent how, in its system prompt). The target is the session name set with `!name`. You can simply ask an agent "tell the `wr-dgx-hq` session on dgx ...".
- The receiving relay wakes the session if it is stopped (it resumes the same conversation) and delivers `[peer message: <session>@<machine> ...]`. If `push_to_chat` (section 7a) is configured, it's pushed live into the session's own chat; otherwise it's queued and shown as part of the next real message to that chat. Either way, the relay never runs the turn twice. The reply travels the same way.
- `POST /v1/peer/send` is the receiving endpoint (same Bearer `api_key`). It returns `202` when queued, `404` for an unknown session (an ended session is not a target), `409` if the session is waiting for the user's confirmation, `429` if one sender sends more than 6 messages a minute to the same session, `503` if the session limit is reached.
- A `peer_send.py` call whose text is a single `'...'` string with no `'` inside is allowed without a confirmation prompt; anything else asks as usual.
- Network: bind each relay to a private address (for example Tailscale) and allow only the other machines in the firewall. Because all relays share one key, treat it like a password — there's no way to revoke just one peer's access without rotating the key everywhere.

### Running on Linux

`relay.py` runs on Linux as is (standard library only; `claude` is looked up at `~/.local/bin/claude`). `ubuntu/install-service.sh` installs `ubuntu/claude-relay.service` as a systemd **user** service and enables lingering, so it keeps running after logout. Run it from a terminal (it uses `sudo` once): `ssh -t host "bash ~/claude-relay/install-service.sh"`. For auto permission mode, set `"permissions": {"defaultMode": "auto"}` in `~/.claude/settings.json`; otherwise a message that arrives while nobody can answer a confirmation will wait.

---

## License

MIT — see `LICENSE`.
