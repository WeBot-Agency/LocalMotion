# LocalMotion Agent Skill

**LocalMotion — Know You Can.**

This file is the reference for any AI agent asked to help set up or operate
LocalMotion (the local inference engine manager). LocalMotion runs on
`http://localhost:8999` and is managed by the macOS LaunchAgent
`com.engine-manager`. Everything below is done over plain HTTP against the
local API — no SSH, no special tooling.

> Brand note: LocalMotion is named for a train — a little locomotive that
> could. The story's line is "I think I can, I think I can." The tagline is
> **"Know You Can."**

---

## 1. Installation & first run

LocalMotion is a single-file Python server — stdlib only, no pip packages.
Install it from a clone of the repository.

**Prerequisites**

- macOS (the app and its LaunchAgent are macOS-only)
- Python 3 (developed against `/opt/homebrew/bin/python3`; stdlib only)
- The engines you want to manage, installed however you normally install them
  (e.g. `ollama`, `mlx_lm.server`, `llama-server`)
- An external volume for model downloads — the API refuses internal-disk paths
  by design (default `/Volumes/models/llm`, configurable in §5)

**Install**

```bash
git clone https://github.com/WeBot-Agency/LocalMotion.git
cd LocalMotion
cp config.example.json config.json   # the server needs a config to start
python3 server.py                    # UI + API at http://localhost:8999
```

`config.json` is the source of truth (engines, custom_frameworks, settings) and
is deliberately not committed — it holds your machine's paths. The example
starts with no engines; add them from the UI or by editing the file (§3).
Verify the server is up:

```bash
curl -sf http://localhost:8999/api/engines >/dev/null && echo LocalMotion up
```

**Run as a service (recommended)**

To keep LocalMotion running across reboots and restart it on failure, install
the LaunchAgent. From the clone directory, point the plist template at your
clone, then load it:

```bash
sed -i '' "s|__APP_DIR__|$PWD|g" com.engine-manager.plist
mkdir -p logs
cp com.engine-manager.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.engine-manager.plist
```

The template runs `/opt/homebrew/bin/python3`; on Intel Macs or other Python
installs, adjust the interpreter path in the plist too. Restart after code
changes — **only** via the LaunchAgent, never a manual second copy:

```bash
rm -rf __pycache__
launchctl kickstart -k gui/$(id -u)/com.engine-manager
```

Logs land in `logs/stdout.log` and `logs/stderr.log`.

**Verify**

1. `curl -sf http://localhost:8999/api/engines` returns JSON (health check).
2. The UI at `http://localhost:8999` loads and shows engine/harness cards.
3. Detected engines appear with live status; add any missing ones (§3).

The rest of this skill covers operating a running instance: engines (§3),
models & Modelfiles (§4), HuggingFace downloads (§5), harness registries (§6),
harness lifecycle (§7), detection & tracking (§8), and troubleshooting (§9).

## 2. Service basics

| Item | Value |
|---|---|
| URL | `http://localhost:8999` (UI at `/`) |
| App directory | wherever you cloned LocalMotion (contains `server.py` and `config.json`) |
| Config | `config.json` (engines, custom_frameworks, settings) — keep it clean |
| LaunchAgent | `com.engine-manager` (KeepAlive, RunAtLoad) |
| Restart | `launchctl kickstart -k gui/$(id -u)/com.engine-manager` — **only** this way |
| Logs | `logs/stdout.log`, `logs/stderr.log` |
| Model downloads | External volume only, under `/Volumes/` (default `/Volumes/models`). The API rejects any other path. |
| Python | `/opt/homebrew/bin/python3`, single-file server (`server.py`), stdlib only |

After editing `server.py`: delete `__pycache__/`, then restart via the
LaunchAgent (command above). Never start a second copy manually.

Health check:

```bash
curl -sf http://localhost:8999/api/engines >/dev/null && echo LocalMotion up
```

## 3. Engine lifecycle

Engines are local inference servers (ollama, mlxlm, mlx-serve, llamacpp,
kapitsa, prism, omlx, osaurus, or any custom one). Status detection uses process scan + port check +
model command, in that order of preference.

| Action | Call |
|---|---|
| List all engine statuses | `GET /api/engines` |
| One engine's status | `GET /api/engines/{name}` |
| Start | `POST /api/engines/{name}/start` |
| Stop | `POST /api/engines/{name}/stop` |
| Restart | `POST /api/engines/{name}/restart` |
| Full config dump | `GET /api/engines-config` |

Start/stop kill by PID only (never `pkill -f`), so stopping one engine never
touches unrelated processes.

### Add an engine

```bash
curl -s -X POST http://localhost:8999/api/engines \
  -H 'Content-Type: application/json' -d '{
    "name": "vllm",
    "display_name": "vLLM",
    "start_command": ["vllm", "serve", "model"],
    "process_name": "vllm",
    "status_port": 8000,
    "model_command": ["curl", "-s", "localhost:8000/v1/models"],
    "model_parse": "regex",
    "prefer_running_model": false,
    "env": {"KEY": "VALUE"}
  }'
```

- `name`: lowercase letters/digits/`-`/`_`, unique. `start_command`: non-empty list, required.
- `status_port` optional; `model_command` optional (filesystem scan is the fallback);
  `model_parse`: `"text"` or `"regex"`; `prefer_running_model`: scan running
  processes for loaded models; `env`: optional KEY=VALUE map.

### Edit / remove an engine

- Edit: `PUT /api/engines/{name}` with any subset of the fields above
  (404 if unknown; `start_command` must stay a non-empty list).
- Remove: `DELETE /api/engines/{name}` — stops the engine by PID and deletes
  the config entry only; installed software and models are untouched.

### Complete removal (engine or harness)

`DELETE /api/engines/{name}` only removes the config entry. To also delete the
installed files:

1. `GET /api/engines/{name}/removal-plan` — the paths that would be deleted
   (default install locations are prefilled).
2. `POST /api/engines/{name}/remove-complete` body `{"target_path": "..."}`.

Harnesses work the same way: `GET/POST /api/harnesses/{name}/removal-plan` and
`.../remove-complete`. Deletion is guarded to the `~`, `/Volumes` and
`/Applications` roots, and every removal is logged to `tools/removal-log.txt`.

## 4. Models & Modelfiles

Each engine card lists models with status `loaded` / `available` / `error`.

| Action | Call |
|---|---|
| Read a model's Modelfile | `GET /api/engines/{engine}/models/{model}/modelfile` → `{success, content}` |
| Save a Modelfile | `POST /api/engines/{engine}/models/{model}/modelfile` body `{"content": "..."}` |
| Delete a Modelfile | `DELETE /api/engines/{engine}/models/{model}/modelfile` |

Modelfiles live under `~/.engine-manager/modelfiles/{engine}/{model}.Modelfile`.

### The ollama create-from-Modelfile flow

Ollama models are **not** pulled into a registry by LocalMotion; they are
created from a local Modelfile:

1. Ensure a Modelfile exists (GET/POST above), e.g.
   `~/.engine-manager/modelfiles/ollama/qwen3.Modelfile` with
   `FROM ./qwen3.gguf`, `PARAMETER temperature 0.7`, etc.
2. Register it:
   `POST /api/frameworks/ollama/models/{model}` body
   `{"path": "~/.engine-manager/modelfiles/ollama/{model}.Modelfile", "engine": "ollama"}`
   → runs `ollama create` under the hood.
3. Verify: `GET /api/frameworks/ollama` should list the model.

## 5. HuggingFace download depot

| Action | Call |
|---|---|
| Browse popular models | `GET /api/hf/browse?library=gguf|mlx&limit=30` |
| Search | `GET /api/hf/search?search={q}&library=&limit=` |
| Model detail (files, sizes) | `GET /api/hf/model/{model_id}` (URL-encode the id) |
| Start a download | `POST /api/hf/download` body `{"model_id": "...", "filename": "...", "framework": "ollama", "overrides": {}}` → `{job_id}` |
| Poll progress | `GET /api/hf/download/status/{job_id}` → `{status: downloading|done|error, progress_pct, bytes_done, bytes_total, message, result}` |
| List downloaded | `GET /api/hf/downloaded` |
| Delete a downloaded model | `POST /api/hf/delete` body `{"model_name": "..."}` (removes files + framework registrations) |

Download location setting:

- `GET /api/settings` → `{"hf_download_root": "/Volumes/models/..."}`
- `PUT /api/settings` body `{"hf_download_root": "/Volumes/..."}` — must be an
  absolute path under `/Volumes/`; the internal disk is refused by design.

## 6. Frameworks (harness registries)

"Frameworks" are the agent/harness registries a model can be added to.
Detected where present: **Pi**, **OpenLMX**, **Ollama** — plus **OpenMausBot**
(lifecycle-only, no model registry). User-registered **custom harnesses** join
via an explicit config-file path.

| Action | Call |
|---|---|
| List frameworks | `GET /api/frameworks` |
| Models + config path of one | `GET /api/frameworks/{fw}` (also `/models` suffix) |
| Add model to framework | `POST /api/frameworks/{fw}/models/{model}` body `{"path": "", "engine": "{engine}"}` |
| Remove model | `DELETE /api/frameworks/{fw}/models/{model}` body `{"engine": "{engine}"}` |
| Per-model harness settings | `GET/PUT /api/frameworks/{fw}/models/{model}/settings` (PUT body `{"content": "<json text>"}`; content must be a JSON object) |
| Add custom harness | `POST /api/frameworks/custom` body `{"name": "my-agent", "display_name": "My Agent", "config_path": "/abs/path/config.json"}` |
| Remove custom harness | `DELETE /api/frameworks/custom/{fw}` (config file untouched) |

## 7. Harness lifecycle (Pi + OpenMausBot)

The Harnesses section starts/stops lifecycle services — currently the **Pi
Mobile gateway** and the **OpenMausBot app**.

| Action | Call |
|---|---|
| List harnesses + status | `GET /api/harnesses` |
| One harness status | `GET /api/harnesses/{name}` |
| Start / stop / restart | `POST /api/harnesses/{name}/start|stop|restart` |

**OpenMausBot stops via a graceful quit only** — a signal kill would make
launchd restart it instantly. Keep the Pi gateway healthy: after any harness
operation, re-check `GET /api/harnesses` and confirm `running: true` for pi.

## 8. Detection & Tracking

The Detection panel (UI button **◉ Detection**, or open
`http://localhost:8999/#catalog`) manages what LocalMotion tracks. Every known
engine and harness is listed with its live detection state.

| Action | Call |
|---|---|
| List catalog (engines + harnesses, tracked/detected/hidden state) | `GET /api/catalog` |
| Track / untrack an engine | `POST /api/catalog` `{"kind":"engine","name":"...","action":"track"\|"untrack"}` |
| Track / untrack a harness | `POST /api/catalog` `{"kind":"harness","name":"...","action":"retrack"\|"untrack"}` |
| Hide / restore | `POST /api/catalog` `{"kind":"...","name":"...","action":"hide"\|"unhide"}` |
| Point at a location | `POST /api/catalog` `{"kind":"...","name":"...","action":"point","location":"/abs/path"}` |

Behavior notes:

- A checkbox is checked when the entry is **tracked** (engine present in
  `config.json`, or harness detected and not untracked).
- **Untracking an engine never stops it** — it may be serving sessions. Its
  config is stashed and restored on re-track.
- **Untracking a harness** only hides its card; its files are never touched.
- **Point to location** saves an absolute path used for detection and, on
  re-track, as the engine's `start_command[0]` (when it was a bare binary name).
- Hidden / untracked state lives in `config.json` under `settings.catalog`;
  the main engine/harness panes respect it.

## 9. Troubleshooting

- **Manager not responding**: `launchctl list | grep engine-manager`; check
  `logs/stderr.log`; restart with the kickstart command in §2.
- **Engine stuck "starting"**: status comes from port/process checks; wait one
  refresh cycle (UI polls every 2 s), then `POST .../restart`.
- **Stop hit the wrong process**: should be impossible — stops are PID-based.
  If it happens, report it; do not paper over it.
- **Download rejected**: `hf_download_root` must be under `/Volumes/`.
- **ollama create failed**: check the Modelfile path exists and the `FROM`
  file is present; re-run the POST from §4.
- **config.json corruption**: restore from `tools/config.json.bak-*` (backups
  are taken before edits by convention).

## 10. Ground rules for agents

1. Design/visual changes must not alter any endpoint, payload or behavior.
2. Back up every changed file to `tools/` (`<file>.bak-<UTC timestamp>`) first.
3. Delete `__pycache__` after `server.py` changes; restart only via
   `com.engine-manager`.
4. Don't disturb live services you weren't asked to touch — inference
   engines, harnesses, and unrelated apps on the machine.
5. Never execute OpenMausBot stop/restart as a side effect.
6. Keep `config.json` clean; model downloads go to `/Volumes/` only.
7. One failed attempt ends the run: report, don't retry blindly.

*"I think I can, I think I can." — The Little Train That Could*