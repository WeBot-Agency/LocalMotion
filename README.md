<div align="center">

<img src="docs/logo.svg" width="96" alt="LocalMotion rail-train logo" />

# 🚂 LocalMotion

**Know You Can.**

A local inference engine & harness manager for macOS.
Single-file Python server, stdlib only, no dependencies.

[Quick start](#quick-start) · [Configuration](#configuration) · [Agent skill](docs/agent-skill.md) · [Contributing](CONTRIBUTING.md)

</div>

---

LocalMotion is a control panel for the local AI engines running on your Mac —
Ollama, MLXLM, MLX-Serve, llama.cpp, Kapitsa, OpenLMX, or anything you add yourself —
plus the agent harnesses (Pi, OpenMausBot, custom ones) that consume them.
It serves a dark "locomotive-night" themed UI on **port 8999** and a plain
HTTP API, and it is managed by a macOS LaunchAgent.

The name comes from a train: a little locomotive that could — the story's
line is *"I think I can, I think I can."*

> Formerly "Engine Manager" — same app, same API, new brand.

## Features

- **Engine lifecycle** — start / stop / restart any engine. Stops are PID-based
  (never pattern-kill), so stopping one engine never touches unrelated processes.
- **Status detection** — process scan + port check + model command, in that
  order of preference. The UI polls every 2 seconds.
- **Detection & Tracking** — a Detection panel lists every known engine and
  harness. Checkboxes are auto-checked for anything tracked or detected on the
  machine; uncheck to **stop tracking** (an engine's config is stashed and
  restored on re-track, and untracking never stops a running engine). Anything
  **not detected** offers *Point to location* (an absolute path used for
  detection and as the start command on re-track) or *Hide*; hidden entries
  rest in a collapsible section with *Restore*. State persists in
  `config.json` and the main panes respect it.
- **Add / edit / remove engines** from the UI. Removal offers two options:
  **"From LocalMotion"** (deletes the config entry only — installed software
  and models are untouched) and **"Completely"** (macOS-only: checks the
  default install locations `~/.<name>`, `~/Library/Application Support/<Name>`,
  `/Applications/<Name>.app`; found paths are prefilled, deletion is guarded to
  your home directory, `/Volumes` and `/Applications` roots, and every removal is logged).
- **Every config entry is visible and removable.** The config file is the
  source of truth: whether an entry was added through the UI or edited directly
  into the file, it renders as a card. A broken entry (missing command,
  unresolvable status) renders as an obvious **error card** — red `!!` badge,
  red status, and a banner stating exactly why — never silently dropped.
- **Harnesses** — detected agent harness registries (Pi, OpenLMX, Ollama) plus
  user-registered **custom harnesses** by explicit config path. Per-model
  harness settings are editable in the UI.
- **Harness lifecycle** — start/stop/restart controls for harness *services*:
  the Pi Mobile gateway (health-verified) and the OpenMausBot app (graceful
  quit only — never signal-killed, because its autostart agent would restart it).
- **HuggingFace depot** — browse/search GGUF and MLX models, download with
  progress tracking to an external volume (configurable, `/Volumes/` only by
  design), auto-generate an Ollama Modelfile, register with `ollama create`,
  and delete with confirmation.
- **Modelfiles** — per-model Modelfile storage and editing per engine.
- **Drag-reorder UI** — engine and harness cards reorder by drag; the engines/
  harnesses split has a draggable divider; layout persists in localStorage.
- **Agent skill** — [`docs/agent-skill.md`](docs/agent-skill.md) lets any AI
  agent operate LocalMotion entirely over the local HTTP API.

## Requirements

- macOS (the app and its LaunchAgent are macOS-only)
- Python 3 (developed against `/opt/homebrew/bin/python3`; stdlib only —
  no pip packages)
- The engines you want to manage, installed however you normally install them
  (e.g. `ollama`, `mlx_lm.server`, `llama-server`)
- An external volume for model downloads (the API refuses internal-disk paths
  by design)

## Quick start

```bash
git clone https://github.com/WeBot-Agency/LocalMotion.git
cd LocalMotion
cp config.example.json config.json   # the server needs a config to start
python3 server.py                    # UI at http://localhost:8999
```

To run it as a service (KeepAlive, restarts on failure):

1. Point `com.engine-manager.plist` at your clone. From the clone directory:

   ```bash
   sed -i '' "s|__APP_DIR__|$PWD|g" com.engine-manager.plist
   ```

   The template runs `/opt/homebrew/bin/python3`; on Intel Macs or other
   Python installs, adjust the interpreter path in the plist as well.
2. Create the log directory, then copy the plist and load it:

```bash
mkdir -p logs
cp com.engine-manager.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.engine-manager.plist
```

Restart after code changes — **only** via the LaunchAgent, never a manual
second copy:

```bash
rm -rf __pycache__
launchctl kickstart -k gui/$(id -u)/com.engine-manager
```

Health check:

```bash
curl -sf http://localhost:8999/api/engines >/dev/null && echo LocalMotion up
```

Logs land in `logs/stdout.log` and `logs/stderr.log`.

## Configuration

`config.json` (next to `server.py`, created from `config.example.json` on
first run) is the **source of truth** and is deliberately not committed — it
holds your machine's paths and commands.
Every entry in it renders as a card on the page and is removable through the
same ✕ flow, however it got there. The file is read at startup; the UI's
add/edit/remove applies changes immediately and persists them.

```json
{
  "engines": {
    "myengine": {
      "display_name": "My Engine",
      "start_command": ["my-server", "--port", "8080"],
      "status_port": 8080,
      "process_name": "my-server",
      "model_command": ["curl", "-s", "localhost:8080/v1/models"],
      "model_parse": "text",
      "prefer_running_model": true,
      "exclude_patterns": ["noisy-model"],
      "env": {"MY_HOME": "/Volumes/models/myengine"}
    }
  },
  "settings": {
    "hf_download_root": "/Volumes/models/llm"
  },
  "custom_frameworks": {
    "my-agent": {
      "display_name": "My Agent",
      "config_path": "/Volumes/models/my-agent/config.json"
    }
  }
}
```

| Field | Meaning |
|---|---|
| `display_name` | Card title |
| `start_command` | Non-empty argv list used to start the engine (required) |
| `status_port` | Local port probed for status (optional) |
| `process_name` | Process name matched for status detection |
| `model_command` | Command whose stdout lists model names (optional; filesystem scan is the fallback) |
| `model_parse` | `"text"` (one name per line) or `"regex"` |
| `prefer_running_model` | Show only models loaded in the running process, if any |
| `exclude_patterns` | Substrings excluded from model listings |
| `env` | Optional KEY=VALUE map set when starting |

- `settings.hf_download_root` — HuggingFace download location; must be an
  absolute path under `/Volumes/`.
- `custom_frameworks` — user-registered harnesses by explicit config path,
  used when auto-detection is not possible.

Runtime state lives outside the repo and outside config: the download
registry and Modelfiles under `~/.engine-manager/`, and the removal log at
`tools/removal-log.txt`.

## Have your agent do it

Hand your AI agent this repository, the same way you would any other GitHub
project. [`docs/agent-skill.md`](docs/agent-skill.md) carries the detailed
setup — install, first run, and LaunchAgent service install — plus the full
operations API, so your agent can get LocalMotion running and then manage
every engine, model, and harness for you over the local HTTP API.

A one-line prompt is enough:

> "Go to https://github.com/WeBot-Agency/LocalMotion, read the README and
> docs/agent-skill.md, and get LocalMotion running for me."

## API overview

All endpoints are local (`http://localhost:8999`). Full details, including
payloads, are in [`docs/agent-skill.md`](docs/agent-skill.md).

| Area | Endpoints |
|---|---|
| Engines | `GET/POST /api/engines`, `GET/PUT/DELETE /api/engines/{name}`, `POST /api/engines/{name}/start\|stop\|restart`, `GET /api/engines/{name}/removal-plan`, `POST /api/engines/{name}/remove-complete` |
| Models & Modelfiles | `GET/POST/DELETE /api/engines/{engine}/models/{model}/modelfile` |
| Harnesses (registries) | `GET /api/frameworks`, `GET/POST/DELETE /api/frameworks/{name}/models/{model}`, `GET/PUT /api/frameworks/{name}/models/{model}/settings`, `POST /api/frameworks/custom`, `DELETE /api/frameworks/custom/{name}`, `GET/POST /api/harnesses/{name}/removal-plan\|remove-complete` |
| Harness lifecycle | `GET /api/harnesses`, `POST /api/harnesses/{name}/start\|stop\|restart` |
| HuggingFace | `GET /api/hf/search`, `GET /api/hf/browse`, `GET /api/hf/model/{id}`, `POST /api/hf/download`, `GET /api/hf/download/status/{job_id}`, `GET /api/hf/downloaded`, `POST /api/hf/delete` |
| Settings & misc | `GET/PUT /api/settings`, `GET /api/browse-list` |
| Detection & tracking | `GET /api/catalog`, `POST /api/catalog` (`track`/`untrack`/`retrack`/`hide`/`unhide`/`point`) |

## Troubleshooting

- **Manager not responding** — `launchctl list | grep engine-manager`, check
  `logs/stderr.log`, then restart via the kickstart command above.
- **Engine stuck "starting"** — status comes from port/process checks; wait
  one refresh cycle (the UI polls every 2 s), then restart it from the card.
- **Code change not taking effect** — delete `__pycache__` and restart via the
  LaunchAgent; a running process does not reload source.
- **Download rejected** — `hf_download_root` must be under `/Volumes/`.
- **`ollama create` failed** — check the Modelfile path exists and its `FROM`
  file is present, then re-register.
- **A card shows a red `!!` error** — the config entry is broken; the banner
  on the card says why (e.g. command not found). Fix the entry in the file or
  remove the card with ✕.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Short version: fork, branch, PR —
and **no auto-merge, ever**: every pull request requires human review before
it is merged.

## License

[MIT](LICENSE) © WeBot Agency
