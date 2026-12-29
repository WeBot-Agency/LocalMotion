#!/usr/bin/env python3
"""
Engine Manager — Local inference engine control panel.
Serves on port 8999. Manages Ollama, MLXLM, llama.cpp, OpenLMX.
"""

import http.server
import json
import re
import subprocess
import socket
import os
import signal
import sys
import threading
import time
import shutil
from pathlib import Path


def find_files(directory, pattern):
    """Find files matching a glob pattern in a directory."""
    import fnmatch
    try:
        for root, dirs, files in os.walk(directory):
            for f in files:
                if fnmatch.fnmatch(f, pattern):
                    return True
    except Exception:
        pass
    return False



PORT = 8999
CONFIG_PATH = Path(__file__).parent / "config.json"


# ── Detection catalog (built-in presets for the Detection & Tracking UI) ──
# Generic defaults only — NO personal paths here (server.py is mirrored to the
# public repo). Tracked engines use their config.json entry; presets are for
# fresh installs and re-tracking. Untracked engines keep their last config in
# settings.catalog.stashed so untrack/retrack never loses user settings.
_KNOWN_ENGINES = [
    {"name": "ollama", "display_name": "Ollama",
     "start_command": ["ollama", "serve"], "process_name": "ollama",
     "status_port": 11434, "model_command": ["ollama", "list"],
     "model_parse": "regex", "detect_binary": "ollama"},
    {"name": "mlxlm", "display_name": "MLXLM",
     "start_command": ["mlx_lm.server"], "process_name": "mlx_lm.server",
     "status_port": 8080,
     "model_command": ["python3", "-c", "import json,urllib.request; data=json.loads(urllib.request.urlopen('http://localhost:8080/v1/models').read()); [print(m['id']) for m in data.get('data',[])]"],
     "model_parse": "text", "prefer_running_model": True,
     "detect_binary": "mlx_lm.server"},
    {"name": "mlx-serve", "display_name": "MLX-Serve",
     "start_command": ["open", "-a", "MLX-Serve"], "process_name": "MLXCore",
     "status_port": 11234,
     "model_command": ["python3", "-c", "import json,urllib.request; data=json.loads(urllib.request.urlopen('http://localhost:11234/v1/models').read()); [print(m['id']) for m in data.get('data',[])]"],
     "model_parse": "text", "prefer_running_model": False,
     "detect_app": "/Applications/MLX-Serve.app"},
    {"name": "llamacpp", "display_name": "llama.cpp",
     "start_command": ["llama-server"], "process_name": "llama-server",
     "status_port": None, "model_command": None, "model_parse": "regex",
     "prefer_running_model": True,
     "exclude_patterns": ["prism-llama", "ollama", "sha256-"],
     "detect_binary": "llama-server"},
    {"name": "kapitsa", "display_name": "Kapitsa",
     "start_command": ["kapitsa", "serve"], "process_name": "kapitsa",
     "status_port": 8008, "model_command": None, "model_parse": "text",
     "prefer_running_model": False, "detect_binary": "kapitsa"},
    {"name": "prism", "display_name": "Prism (llama.cpp)",
     "start_command": ["llama-server"], "process_name": "prism-llama",
     "status_port": 8081, "model_command": None, "model_parse": "regex",
     "prefer_running_model": True, "detect_binary": None},
    {"name": "omlx", "display_name": "OpenLMX",
     "start_command": ["omlx-server"], "process_name": "omlx-server",
     "status_port": 8011,
     "model_command": ["python3", "-c", "import json,os; [print(k) for k in json.load(open(os.path.expanduser('~/.omlx/model_settings.json'))).get('models',{}).keys()]"],
     "model_parse": "text", "detect_binary": "omlx-server"},
    {"name": "osaurus", "display_name": "Osaurus",
     "start_command": ["osaurus"], "process_name": "osaurus",
     "status_port": 1337, "model_command": None, "model_parse": "text",
     "prefer_running_model": False, "detect_binary": "osaurus"},
]

_KNOWN_HARNESSES = [
    {"name": "pi", "display_name": "Pi",
     "detect_dir": "~/.pi", "config_path": "~/.pi/agent/models.json"},
    {"name": "openmausbot", "display_name": "OpenMausBot",
     "detect_app": "/Applications/OpenMausBot.app", "lifecycle_only": True},
    {"name": "omlx", "display_name": "OpenLMX",
     "detect_dir": "~/.omlx", "config_path": "~/.omlx/model_settings.json"},
    {"name": "ollama", "display_name": "Ollama (registry)",
     "detect_binary": "ollama", "config_path": "~/.ollama/models"},
]


class EngineManager:
    def __init__(self, config_path):
        with open(config_path) as f:
            self.config = json.load(f)
        self.processes = {}  # engine_name -> Popen or None (external)
        self.status_cache = {}
        self.status_lock = threading.Lock()
        self._discover_existing()

    def _discover_existing(self):
        """Find running engine processes at startup."""
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid,command"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return
            for name, cfg in self.config["engines"].items():
                pname = cfg.get("process_name", "")
                if not pname:
                    continue
                for line in result.stdout.split("\n")[1:]:
                    parts = line.strip().split()
                    if len(parts) < 2:
                        continue
                    argv0 = parts[1]
                    if os.path.basename(argv0) != pname and f"/{pname}/" not in argv0:
                        continue
                    if parts:
                        try:
                            pid = int(parts[0])
                            os.kill(pid, 0)  # Check if alive
                            self.processes[name] = None  # External process
                        except (ValueError, ProcessLookupError, OSError):
                            pass
        except Exception:
            pass

    def check_port(self, port):
        if not port:
            return False
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            ok = sock.connect_ex(("127.0.0.1", port)) == 0
            sock.close()
            return ok
        except OSError:
            return False
    def _format_bytes(self, n):
        try:
            n = float(n)
        except (TypeError, ValueError):
            return ""
        if n >= 1073741824:
            return f"{n / 1073741824:.1f} GB"
        if n >= 1048576:
            return f"{n / 1048576:.0f} MB"
        return ""

    def _scan_kapitsa_models(self, engine_name, engine_config):
        """List available kapitsa models from its OpenAI-compatible API."""
        port = engine_config.get("status_port")
        if not port:
            return []
        try:
            result = subprocess.run(
                ["curl", "-s", "--max-time", "5", f"http://127.0.0.1:{port}/v1/models"],
                capture_output=True, text=True, timeout=8,
            )
            if result.returncode != 0:
                return []
            data = json.loads(result.stdout)
            models = []
            models = []
            for m in data.get("data", []):
                if not m.get("downloaded", True):
                    continue
                models.append({
                    "name": m.get("id", ""),
                    "status": "loaded" if m.get("active") else "available",
                    "size": self._format_bytes(m.get("bytes", 0)),
                    "last_active": "",
                })
            # Fill in sizes missing from the API (e.g. the active model) from disk
            disk_root = "/Volumes/models/llm/kapitsa/models/"
            for m in models:
                if m["size"]:
                    continue
                base = m["name"].split(":")[0]
                try:
                    for entry in sorted(os.listdir(disk_root)):
                        if entry.startswith(base) and os.path.isdir(os.path.join(disk_root, entry)):
                            total = 0
                            for root, dirs, files in os.walk(os.path.join(disk_root, entry)):
                                for f in files:
                                    if f.endswith((".safetensors", ".gguf", ".bin")):
                                        try:
                                            total += os.path.getsize(os.path.join(root, f))
                                        except OSError:
                                            pass
                            m["size"] = self._format_bytes(total)
                            break
                except OSError:
                    pass
            return models
        except Exception:
            return []

    def get_models(self, engine_name, engine_config, engine_status="unknown"):
        # Kapitsa: list all available models from its API (any can be loaded on demand)
        if engine_name == "kapitsa":
            models = self._scan_kapitsa_models(engine_name, engine_config)
            if models:
                models.sort(key=lambda m: (0 if m["status"] == "loaded" else 1, m["name"].lower()))
                return models
            # Port not listening: fall back to filesystem scan
            return self._scan_filesystem_models(engine_name, engine_config)

        # For engines with prefer_running_model, check what's actually loaded
        if engine_config.get("prefer_running_model"):
            running_models = self._scan_running_models(engine_name, engine_config)
            if running_models:
                # Return only running models for engines with prefer_running_model
                for m in running_models:
                    m["status"] = "loaded"
                return running_models
        
        # For ollama, check running models via /api/ps
        if engine_name == "ollama":
            try:
                result = subprocess.run(
                    ["curl", "-s", "http://localhost:11434/api/ps"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    ps_data = json.loads(result.stdout)
                    if ps_data and "models" in ps_data:
                        loaded_names = set(m["name"] for m in ps_data["models"])
                        # Get all models from ollama list
                        list_result = subprocess.run(
                            ["ollama", "list"],
                            capture_output=True, text=True, timeout=5,
                        )
                        if list_result.returncode == 0:
                            all_models = self._parse_models(list_result.stdout, "regex")
                            # Mark loaded models as 'loaded'
                            for m in all_models:
                                mname = m["name"].split()[0]  # Just the model name
                                if mname in loaded_names:
                                    m["status"] = "loaded"
                                else:
                                    m["status"] = "available"
                            # Sort: loaded models first
                            all_models.sort(key=lambda m: (0 if m["status"] == "loaded" else 1, m["name"].lower()))
                            return all_models
            except Exception:
                pass
        
        # Fallback: use model_command
        if "model_command" in engine_config and engine_config["model_command"] is not None:
            try:
                result = subprocess.run(
                    engine_config["model_command"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    models = self._parse_models(result.stdout, engine_config.get("model_parse", "text"))
                    if models:
                        return models
            except Exception:
                pass
        
        # If no models found from any source, scan filesystem
        fs_models = self._scan_filesystem_models(engine_name, engine_config)
        if fs_models:
            return fs_models
        return []

    def _scan_filesystem_models(self, engine_name, engine_config):
        """Scan model directories on disk when engines report no models."""
        models = []
        seen = set()

        # Engine-specific directory and format mapping
        engine_dirs = {
            # mlx_lm.server serves from the HuggingFace cache — NOT the shared
            # /Volumes/models depot, which holds other engines' models (osaurus,
            # kapitsa, lmstudio) and non-models. Scanning the depot made the
            # mlxlm card list other engines' stuff (fixed 2026-12-29).
            "mlxlm": {
                "dirs": [os.path.expanduser("~/.cache/huggingface/hub")],
                "formats": ["safetensors", "mlx"],
            },
            # MLX-Serve (MLX-Serve.app / MLXCore) discovers models under
            # ~/.mlx-serve/models, nested one level as org/model.
            "mlx-serve": {
                "dirs": [os.path.expanduser("~/.mlx-serve/models")],
                "formats": ["safetensors", "mlx"],
                "nested": True,
            },
            "llamacpp": {
                "dirs": ["/Volumes/models/llm/", "/Volumes/models/hub/"],
                "formats": ["gguf"],
            },
            "omlx": {
                "dirs": ["/Volumes/models/hub/"],
                "formats": ["safetensors", "mlx", "gguf"],
            },
            "prism": {
                "dirs": [os.path.expanduser("~/models-prism/")],
                "formats": ["gguf"],
            },
            "kapitsa": {
                "dirs": ["/Volumes/models/llm/kapitsa/models/"],
                "formats": ["safetensors"],
            },
        }

        config = engine_dirs.get(engine_name)
        if not config:
            return models

        for model_dir in config["dirs"]:
            if not os.path.isdir(model_dir):
                continue
            # Collect (display_name, path) pairs; nested layouts (org/model)
            # expand to their model subdirs so the list shows real models.
            entries = []
            for entry in sorted(os.listdir(model_dir)):
                full_path = os.path.join(model_dir, entry)
                if not os.path.isdir(full_path):
                    continue
                if entry.startswith("."):
                    continue
                if config.get("nested"):
                    try:
                        subs = [s for s in sorted(os.scandir(full_path), key=lambda x: x.name)
                                if s.is_dir() and not s.name.startswith(".")]
                    except (PermissionError, OSError):
                        subs = []
                    if subs:
                        entries.extend((entry + "/" + s.name, s.path) for s in subs)
                        continue
                entries.append((entry, full_path))

            for entry, full_path in entries:
                try:
                    if not any(os.scandir(full_path)):
                        continue
                except (PermissionError, OSError):
                    continue

                # For hub dirs, skip stub downloads
                if "hub" in model_dir and "--" in entry:
                    blobs_dir = os.path.join(full_path, "blobs")
                    if not os.path.isdir(blobs_dir):
                        continue
                    blob_files = [f for f in os.listdir(blobs_dir) if os.path.isfile(os.path.join(blobs_dir, f))]
                    if not blob_files:
                        continue

                # Check file formats based on engine
                has_format = False
                for fmt in config["formats"]:
                    if fmt == "gguf":
                        if find_files(full_path, "*.gguf"):
                            has_format = True
                            break
                    elif fmt == "safetensors":
                        if find_files(full_path, "*.safetensors"):
                            has_format = True
                            break
                    elif fmt == "mlx":
                        config_path = os.path.join(full_path, "config.json")
                        if os.path.isfile(config_path):
                            try:
                                with open(config_path) as f:
                                    cfg = json.load(f)
                                if "mlx" in str(cfg.get("model_type", "")).lower() or \
                                   "mlx" in str(cfg.get("quantization_config", {})).lower():
                                    has_format = True
                                    break
                            except Exception:
                                pass

                if not has_format:
                    continue

                # Use the dir name as model name
                model_name = entry
                if "hub" in model_dir and "--" in model_name:
                    model_name = model_name.replace("models--", "").replace("--", "/")
                if model_name not in seen:
                    seen.add(model_name)
                    seen.add(model_name)
                    # Calculate total size of model files
                    total_size = 0
                    try:
                        for root, dirs, files in os.walk(full_path):
                            for f in files:
                                if f.endswith((".gguf", ".safetensors", ".bin")):
                                    try:
                                        total_size += os.path.getsize(os.path.join(root, f))
                                    except (OSError, PermissionError):
                                        pass
                    except (OSError, PermissionError):
                        pass
                    # Format size
                    if total_size > 1073741824:  # GB
                        size_str = f"{total_size / 1073741824:.1f} GB"
                    elif total_size > 1048576:  # MB
                        size_str = f"{total_size / 1048576:.0f} MB"
                    else:
                        size_str = ""
                    models.append({"name": model_name, "status": "available", "size": size_str, "last_active": ""})
        return models
    def _scan_running_models(self, engine_name, engine_config):
        """Extract model names from running engine process command lines."""
        models = []
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid,command"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return models

            pname = engine_config.get("process_name", "")
            if not pname:
                return models
            model_flags = {"--model", "-m", "--path", "--hf-repo", "--model-path"}

            for line in result.stdout.split("\n")[1:]:
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                argv0 = parts[1]
                if os.path.basename(argv0) != pname and f"/{pname}/" not in argv0:
                    continue
                # Exclude processes that match engine-specific patterns
                exclude_patterns = engine_config.get("exclude_patterns", [])
                if any(p in line for p in exclude_patterns):
                    continue
                for i, part in enumerate(parts[1:], 1):
                    if part in model_flags and i + 1 < len(parts):
                        model_path = parts[i + 1]
                        model_name = os.path.basename(model_path)
                        if model_name not in [m["name"] for m in models]:
                            models.append({"name": model_name, "status": "loaded"})
        except Exception:
            pass
        return models

    def _parse_models(self, output, parse_type):
        if parse_type == "text":
            models = []
            for line in output.strip().split("\n"):
                name = line.strip()
                # Skip headers and empty lines
                if not name or name.startswith("NAME") or name.startswith("number of models"):
                    continue
                if name and len(name) > 2:
                    models.append({"name": name, "status": "available"})
            return models

        if parse_type == "regex":
            import re
            models = []
            for line in output.strip().split("\n"):
                line = line.strip()
                if not line or line.startswith("NAME") or line.startswith("number of models"):
                    continue
                if line.startswith(("load_", "ggml_", "OMP:")):
                    continue
                # Handle numbered list format
                m = re.match(r'^\s*\d+\.\s+(.+)$', line)
                if m:
                    name = m.group(1).strip()
                    models.append({"name": name, "status": "available"})
                else:
                    # Handle column format (ollama list): extract name, size, last active
                    # Format: name id size last_active
                    parts = line.split()
                    if len(parts) >= 1:
                        name = parts[0]
                        size = ""
                        last_active = ""
                        # Try to find size (e.g., "13 GB", "6.1 GB", "274 MB")
                        for i in range(1, len(parts) - 1):
                            # Check for "13 GB" or "6.1 GB" pattern
                            if (parts[i].replace('.', '').isdigit() or parts[i].endswith('.0')) and \
                               (parts[i+1] == "GB" or parts[i+1] == "MB"):
                                size = parts[i] + " " + parts[i+1]
                                break
                        # Try to find last active time (e.g., "About an hour ago", "2 days ago")
                        # Look for time-related patterns after the size
                        for i in range(len(parts) - 1, 0, -1):
                            if parts[i] in ["ago", "minutes", "days", "weeks", "months"]:
                                # Found end of time expression, work backwards
                                j = i
                                while j > 0 and parts[j-1] not in ["GB", "MB"] and not parts[j-1].isdigit():
                                    j -= 1
                                last_active = " ".join(parts[j:i+1])
                                break
                        if name and len(name) > 2:
                            models.append({
                                "name": name,
                                "status": "available",
                                "size": size,
                                "last_active": last_active
                            })
            return models
        return []
    def _find_engine_pids(self, engine_config):
        """Return PIDs of running processes matching this engine's process_name."""
        pids = []
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid,command"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return pids
            pname = engine_config.get("process_name", "")
            if not pname:
                return pids
            exclude_patterns = engine_config.get("exclude_patterns", [])
            for line in result.stdout.split("\n")[1:]:
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                argv0 = parts[1]
                argv0_base = os.path.basename(argv0)
                # Strict match: the engine's executable, not any command line
                # that merely mentions the engine name (e.g. a grep for it)
                if argv0_base != pname and f"/{pname}/" not in argv0:
                    continue
                if any(p in line for p in exclude_patterns):
                    continue
                try:
                    pid = int(parts[0])
                    os.kill(pid, 0)
                    pids.append(pid)
                except (ValueError, ProcessLookupError, OSError):
                    pass
        except Exception:
            pass
        return pids

    def _check_external_engine(self, engine_name, engine_config):
        """Check if an externally-managed engine is running via process scan."""
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid,command"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return "inactive"
            pname = engine_config.get("process_name", "")
            if not pname:
                return "inactive"
            exclude_patterns = engine_config.get("exclude_patterns", [])
            for line in result.stdout.split("\n")[1:]:
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                argv0 = parts[1]
                argv0_base = os.path.basename(argv0)
                if argv0_base != pname and f"/{pname}/" not in argv0:
                    continue
                if any(p in line for p in exclude_patterns):
                    continue
                if parts:
                    try:
                        pid = int(parts[0])
                        os.kill(pid, 0)  # Check if alive
                        return "active"
                    except (ValueError, ProcessLookupError, OSError):
                        pass
            return "inactive"
        except Exception:
            return "inactive"

    def get_status(self, engine_name):
        with self.status_lock:
            cached = self.status_cache.get(engine_name)
            if cached and (time.time() - cached.get("_ts", 0)) < 2:
                return {k: v for k, v in cached.items() if k != "_ts"}

        engine_config = self.config["engines"].get(engine_name)
        if not engine_config:
            result = {"status": "unknown", "models": []}
            with self.status_lock:
                self.status_cache[engine_name] = {**result, "_ts": time.time()}
            return result

        process = self.processes.get(engine_name)
        # None = externally-tracked; check process scan. Popen.alive? = our process.
        if process is None:
            status = self._check_external_engine(engine_name, engine_config)
        elif process.poll() is None:
            status = "active" if self.check_port(engine_config.get("status_port")) else "starting"
        else:
            status = "inactive"
        models = self.get_models(engine_name, engine_config, status)
        result = {"status": status, "models": models}

        with self.status_lock:
            self.status_cache[engine_name] = {**result, "_ts": time.time()}
        return result

    def start(self, engine_name):
        engine_config = self.config["engines"].get(engine_name)
        if not engine_config:
            return {"error": f"Engine {engine_name} not found"}

        process = self.processes.get(engine_name)
        if process is not None and process.poll() is None:
            return {"error": "Engine already running"}

        # Check if already running externally (process scan, not just port)
        if process is None and self._check_external_engine(engine_name, engine_config) == "active":
            return {"error": "Engine already running (external)"}
        if process is None and self.check_port(engine_config.get("status_port")):
            return {"error": "Engine already running (external)"}

        try:
            cmd = engine_config["start_command"]
            env = None
            extra_env = engine_config.get("env")
            if extra_env:
                import os as _os
                env = dict(_os.environ)
                env.update(extra_env)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
            self.processes[engine_name] = proc
            with self.status_lock:
                self.status_cache[engine_name] = {"status": "starting", "models": [], "_ts": time.time()}
            return {"success": True}
        except Exception as e:
            return {"error": str(e)}

    def stop(self, engine_name):
        engine_config = self.config["engines"].get(engine_name)
        if not engine_config:
            return {"error": f"Engine {engine_name} not found"}

        process = self.processes.get(engine_name)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
            self.processes[engine_name] = None

        # Kill external processes by PID (never pkill -f, which would hit
        # unrelated engines such as prism-llama's llama-server)
        for pid in self._find_engine_pids(engine_config):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue
        time.sleep(0.5)
        for pid in self._find_engine_pids(engine_config):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

        with self.status_lock:
            self.status_cache[engine_name] = {"status": "inactive", "models": [], "_ts": time.time()}
        return {"success": True}

    def restart(self, engine_name):
        self.stop(engine_name)
        time.sleep(1)
        return self.start(engine_name)



# ── HuggingFace model browse/download ──────────────────────────────────────
HF_MODELS_ROOT = "/Volumes/models/llm"
HF_REGISTRY_PATH = os.path.expanduser("~/.engine-manager/hf-models.json")
HF_JOBS = {}
HF_JOBS_LOCK = threading.Lock()


def _hf_load_registry():
    try:
        with open(HF_REGISTRY_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _hf_save_registry(reg):
    try:
        os.makedirs(os.path.dirname(HF_REGISTRY_PATH), exist_ok=True)
        with open(HF_REGISTRY_PATH, "w") as f:
            json.dump(reg, f, indent=2)
    except Exception:
        pass


def _hf_new_job(meta):
    import uuid
    job_id = uuid.uuid4().hex[:12]
    with HF_JOBS_LOCK:
        HF_JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress_pct": 0.0,
            "bytes_done": 0,
            "bytes_total": None,
            "message": "queued",
            "meta": meta,
            "result": None,
            "created_at": time.time(),
        }
    return job_id


def _hf_update_job(job_id, **fields):
    with HF_JOBS_LOCK:
        if job_id in HF_JOBS:
            HF_JOBS[job_id].update(fields)


def _hf_get_job(job_id):
    with HF_JOBS_LOCK:
        job = HF_JOBS.get(job_id)
        if not job:
            return None
        return {k: v for k, v in job.items() if k != "meta"}


def _hf_download_worker(job_id, model_id, filename, framework, overrides, root=None):
    """Background: download file, generate Modelfile, register with framework."""
    root = root or HF_MODELS_ROOT
    _hf_update_job(job_id, status="downloading", message="starting download")
    try:
        import hf_client
        import modelfile_gen
        details = hf_client.get_model_details(model_id)
        slug = hf_client.sanitize_slug(model_id)
        model_dir = os.path.join(root, slug)
        os.makedirs(model_dir, exist_ok=True)
        dest = os.path.join(model_dir, filename)

        def progress(done, total):
            pct = round(100.0 * done / total, 1) if total else None
            _hf_update_job(job_id, bytes_done=done, bytes_total=total,
                           progress_pct=pct or 0.0, message=f"downloading {done // (1024*1024)} MB")

        hf_client.download_file(model_id, filename, dest, progress_cb=progress)

        # Generate Modelfile/config
        model_name = slug
        framework_used = framework if framework in ("ollama", "pi", "omlx") else None
        modelfile_path = os.path.join(model_dir, "Modelfile")
        if framework_used == "ollama":
            mf = modelfile_gen.generate_ollama_modelfile(dest, details, overrides)
            with open(modelfile_path, "w") as f:
                f.write(mf)
        elif framework_used == "mlx":
            cfg = modelfile_gen.generate_mlx_config(dest, details, overrides)
            with open(modelfile_path.replace("Modelfile", "config.json"), "w") as f:
                json.dump(cfg, f, indent=2)
        else:
            # Non-ollama: still write the Modelfile for reference
            mf = modelfile_gen.generate_ollama_modelfile(dest, details, overrides)
            with open(modelfile_path, "w") as f:
                f.write(mf)

        # Register with framework
        registration = {"success": False, "message": "no framework registration requested"}
        if framework_used:
            try:
                import frameworks as fw
                if framework_used == "ollama":
                    # ollama create from the generated Modelfile
                    result = subprocess.run(
                        ["ollama", "create", model_name, "-f", modelfile_path],
                        capture_output=True, text=True, timeout=600,
                    )
                    registration = {
                        "success": result.returncode == 0,
                        "message": result.stdout.strip() or result.stderr.strip() or "ollama create failed",
                    }
                else:
                    registration = fw.add_model_to_framework(framework_used, model_name, dest, engine_name="ollama")
            except Exception as e:
                registration = {"success": False, "message": str(e)}

        # Persist registry entry
        registry = _hf_load_registry()
        registry[model_name] = {
            "model_id": model_id,
            "filename": filename,
            "slug": slug,
            "framework": framework_used or framework,
            "path": dest,
            "model_dir": model_dir,
            "modelfile_path": modelfile_path if os.path.isfile(modelfile_path) else None,
            "architecture": details.get("architecture"),
            "context_length": details.get("context_length"),
            "created_at": time.time(),
        }
        _hf_save_registry(registry)

        _hf_update_job(
            job_id,
            status="done",
            progress_pct=100.0,
            bytes_done=os.path.getsize(dest) if os.path.isfile(dest) else 0,
            message="download complete",
            result={
                "model_name": model_name,
                "model_id": model_id,
                "framework": framework_used or framework,
                "path": dest,
                "model_dir": model_dir,
                "modelfile_path": modelfile_path if os.path.isfile(modelfile_path) else None,
                "registration": registration,
            },
        )
    except Exception as e:
        _hf_update_job(job_id, status="error", message=str(e), result={"error": str(e)})


# ── Harness lifecycle (Pi Mobile gateway + OpenMausBot app) ──────────
PI_GATEWAY_SCRIPT = os.path.expanduser("~/.pi/scripts/pi-mobile-gateway.sh")
OMB_APP_PATH = "/Applications/OpenMausBot.app"
OMB_MAIN_PROC = "/Applications/OpenMausBot.app/Contents/MacOS/OpenMausBot"
OMB_QUIT_SCRIPT = 'tell application "OpenMausBot" to quit'
OMB_WAIT_SECONDS = 60


def _omb_main_pids():
    """PIDs of the OpenMausBot main app process (exact path match, helpers excluded)."""
    try:
        out = subprocess.run(["ps", "-axo", "pid,command"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_s, _, cmd = line.partition(" ")
        if cmd.strip() == OMB_MAIN_PROC:
            try:
                pids.append(int(pid_s))
            except ValueError:
                pass
    return pids


def _omb_wait_gone(timeout=OMB_WAIT_SECONDS):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _omb_main_pids():
            return True
        time.sleep(1)
    return not _omb_main_pids()


def _omb_graceful_quit():
    """Graceful quit ONLY. Never signal-kill: launchd com.openmausbot.app.autostart
    has KeepAlive on non-zero exit, so a signal kill restarts the app immediately."""
    if not _omb_main_pids():
        return {"success": True, "message": "OpenMausBot is not running"}
    result = subprocess.run(["osascript", "-e", OMB_QUIT_SCRIPT], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        return {"success": False, "message": (result.stderr.strip() or "osascript quit failed")}
    if not _omb_wait_gone():
        return {"success": False, "message": "OpenMausBot did not exit within %ds after graceful quit" % OMB_WAIT_SECONDS}
    return {"success": True, "message": "OpenMausBot quit gracefully"}


def _omb_start():
    if _omb_main_pids():
        return {"success": True, "message": "OpenMausBot is already running"}
    result = subprocess.run(["open", "-a", OMB_APP_PATH], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        return {"success": False, "message": (result.stderr.strip() or "open -a failed")}
    import time
    deadline = time.time() + 30
    while time.time() < deadline:
        if _omb_main_pids():
            return {"success": True, "message": "OpenMausBot started"}
        time.sleep(1)
    return {"success": False, "message": "OpenMausBot process did not appear within 30s"}


def harness_lifecycle_status(name):
    """Real-state status for a lifecycle harness."""
    if name == "pi":
        if not os.path.isfile(PI_GATEWAY_SCRIPT):
            return {"running": False, "detail": "gateway script not found", "state": "unknown"}
        try:
            result = subprocess.run([PI_GATEWAY_SCRIPT, "status"], capture_output=True, text=True, timeout=60)
        except Exception as e:
            return {"running": False, "detail": str(e), "state": "unknown"}
        detail = (result.stdout or result.stderr).strip()
        return {"running": result.returncode == 0, "detail": detail, "state": "running" if result.returncode == 0 else "stopped"}
    if name == "openmausbot":
        pids = _omb_main_pids()
        return {"running": bool(pids), "detail": ("pid %s" % ", ".join(map(str, pids))) if pids else "not running",
                "state": "running" if pids else "stopped"}
    return {"running": False, "detail": "unknown harness", "state": "unknown"}


def harness_lifecycle_action(name, action):
    """start|stop|restart for a lifecycle harness. Returns {success, message}."""
    if name == "pi":
        if not os.path.isfile(PI_GATEWAY_SCRIPT):
            return {"success": False, "message": "gateway script not found"}
        if action not in ("start", "stop", "restart"):
            return {"success": False, "message": "unknown action"}
        try:
            result = subprocess.run([PI_GATEWAY_SCRIPT, action], capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "gateway script timed out (180s)"}
        except Exception as e:
            return {"success": False, "message": str(e)}
        detail = (result.stdout or result.stderr).strip()
        return {"success": result.returncode == 0, "message": detail or ("gateway %s failed" % action)}
    if name == "openmausbot":
        if action == "start":
            return _omb_start()
        if action == "stop":
            return _omb_graceful_quit()
        if action == "restart":
            quit_result = _omb_graceful_quit()
            if not quit_result["success"] and "not running" not in quit_result["message"]:
                return quit_result
            return _omb_start()
        return {"success": False, "message": "unknown action"}
    return {"success": False, "message": "unknown harness"}


class Handler(http.server.BaseHTTPRequestHandler):
    manager = None


    def do_GET(self):
        import sys
        sys.stderr.write(f"do_GET called with path: {self.path}\n")

        if self.path in ("/", "/index.html"):
            self._serve_html()
        elif self.path == "/api/engines":
            self._api_engines()
        elif self.path == "/api/engines-config":
            self._json_response({
                "engines": self.manager.config.get("engines", {}),
                "custom_frameworks": self.manager.config.get("custom_frameworks", {}),
                "settings": self.manager.config.get("settings", {}),
            })
        elif self.path == "/api/settings":
            self._api_get_settings()
        elif self.path == "/api/frameworks":
            self._api_frameworks()
        elif self.path.startswith("/api/frameworks/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "frameworks":
                self._api_framework_models(parts[2])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "frameworks" and parts[3] == "models":
                self._api_framework_models_list(parts[2])
            elif len(parts) == 6 and parts[0] == "api" and parts[1] == "frameworks" and parts[3] == "models" and parts[5] == "settings":
                self._api_framework_model_settings(parts[2], parts[4])
            else:
                self.send_error(404)
        elif self.path.startswith("/api/engines/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "engines":
                self._api_engine_status(parts[2])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "engines" and parts[3] == "removal-plan":
                self._api_engine_removal_plan(parts[2])
            elif len(parts) == 6 and parts[0] == "api" and parts[1] == "engines" and parts[3] == "models" and parts[5] == "modelfile":
                self._api_model_modelfile(parts[2], parts[4])
            else:
                self.send_error(404)
        elif self.path.startswith("/api/hf/download/status/"):
            job_id = self.path.strip("/").split("/")[-1]
            job = _hf_get_job(job_id)
            if job:
                self._json_response(job)
            else:
                self._json_response({"error": "job not found"}, 404)
        elif self.path.startswith("/api/hf/model/"):
            import urllib.parse
            model_id = urllib.parse.unquote(self.path.strip("/").split("/", 3)[3])
            self._api_hf_model_detail(model_id)
        elif self.path.startswith("/api/hf/search") or self.path.startswith("/api/hf/browse"):
            self._api_hf_search_browse(self.path.startswith("/api/hf/browse"))
        elif self.path.startswith("/api/browse-list"):
            self._api_browse_list(self.path)
        elif self.path == "/api/hf/downloaded":
            self._api_hf_downloaded()
        elif self.path == "/api/catalog":
            self._api_catalog()
        elif self.path == "/api/harnesses":
            self._api_harnesses()
        elif self.path.startswith("/api/harnesses/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "harnesses":
                self._api_harness_status(parts[2])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "harnesses" and parts[3] == "removal-plan":
                self._api_harness_removal_plan(parts[2])
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    def _serve_html(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(HTML_PAGE.encode("utf-8"))

    def _api_engines(self):
        engines = {}
        hidden = set(self._catalog_state()["hidden"].get("engines") or [])
        for name, cfg in self.manager.config["engines"].items():
            if name in hidden:
                continue
            err = self._engine_config_error(cfg)
            if err:
                engines[name] = {"status": "error", "error": err, "models": []}
                continue
            try:
                st = self.manager.get_status(name)
            except Exception as e:
                engines[name] = {"status": "error",
                                 "error": f"status could not be resolved: {e}",
                                 "models": []}
                continue
            err = self._engine_command_missing_error(cfg, st.get("status"))
            if err:
                engines[name] = {"status": "error", "error": err, "models": []}
            else:
                engines[name] = st
        self._json_response(engines)

    def _engine_config_error(self, cfg):
        """Structurally broken config entry -> reason string, else None."""
        if not isinstance(cfg, dict):
            return "config entry is malformed"
        sc = cfg.get("start_command")
        if not isinstance(sc, list) or not sc:
            return "no start command configured"
        first = sc[0]
        if not isinstance(first, str) or not first.strip():
            return "start command is malformed"
        if first.startswith("/") or first.startswith("~"):
            if not os.path.lexists(os.path.expanduser(first)):
                return f"command not found: {first}"
        return None

    def _engine_command_missing_error(self, cfg, status):
        """Bare command not found on any conventional PATH -> error, unless
        the engine is actually running (a running process is not broken)."""
        if status in ("active", "starting"):
            return None
        sc = cfg.get("start_command")
        if not isinstance(sc, list) or not sc:
            return None
        first = str(sc[0])
        if first.startswith("/") or first.startswith("~"):
            return None  # absolute paths are checked in _engine_config_error
        import shutil as _shutil
        extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                 "/usr/sbin", "/sbin", os.path.expanduser("~/bin"),
                 os.path.expanduser("~/.local/bin")]
        path = os.environ.get("PATH", "")
        have = set(path.split(":"))
        for d in extra:
            if d not in have:
                path += ":" + d
        if _shutil.which(first, path=path):
            return None
        return f"command not found: {first}"

    def _api_engine_status(self, engine_name):
        result = self.manager.get_status(engine_name)
        if "error" in result:
            self._json_response(result, 404)
        else:
            self._json_response({engine_name: result})

    def _api_action(self, engine_name, action):
        if action == "start":
            result = self.manager.start(engine_name)
        elif action == "stop":
            result = self.manager.stop(engine_name)
        elif action == "restart":
            result = self.manager.restart(engine_name)
        else:
            result = {"error": "Unknown action"}
        self._json_response(result)
    def _json_response(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api_frameworks(self):
        from frameworks import detect_frameworks
        try:
            frameworks = detect_frameworks(custom=self._custom_frameworks())
            self._json_response(frameworks)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_framework_models(self, framework_name):
        from frameworks import detect_frameworks, get_framework_models
        try:
            frameworks = detect_frameworks(custom=self._custom_frameworks())
            if framework_name not in frameworks:
                self._json_response({"error": "Framework not found"}, 404)
                return
            info = frameworks[framework_name]
            models = get_framework_models(framework_name, info["config_path"])
            self._json_response({"models": models, "config_path": info["config_path"]})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_framework_models_list(self, framework_name):
        self._api_framework_models(framework_name)

    def do_POST(self):
        if self.path == "/api/engines":
            self._api_create_engine()
        elif self.path.startswith("/api/engines/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "engines" and parts[3] == "models" and parts[5] == "modelfile":
                self._api_update_modelfile(parts[2], parts[4])
            elif len(parts) >= 4 and parts[0] == "api" and parts[1] == "engines":
                engine_name = parts[2]
                action = parts[3]
                if action == "start":
                    self._api_action(engine_name, "start")
                elif action == "stop":
                    self._api_action(engine_name, "stop")
                elif action == "restart":
                    self._api_action(engine_name, "restart")
                elif action == "remove-complete":
                    self._api_engine_remove_complete(engine_name)
                else:
                    self._json_response({"error": "Invalid action"}, 400)
            else:
                self._json_response({"error": "Invalid path"}, 400)
        elif self.path.startswith("/api/frameworks/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "frameworks" and parts[2] == "custom":
                self._api_add_custom_framework()
            elif len(parts) == 5 and parts[0] == "api" and parts[1] == "frameworks" and parts[3] == "models":
                self._api_add_model(parts[2], parts[4])
            else:
                self._json_response({"error": "Invalid path"}, 400)
        elif self.path == "/api/catalog":
            self._api_catalog_action()
        elif self.path == "/api/hf/download":
            self._api_hf_download()
        elif self.path == "/api/hf/delete":
            self._api_hf_delete()
        elif self.path.startswith("/api/harnesses/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "harnesses" and parts[3] in ("start", "stop", "restart"):
                self._api_harness_action(parts[2], parts[3])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "harnesses" and parts[3] == "remove-complete":
                self._api_harness_remove_complete(parts[2])
            else:
                self._json_response({"error": "Invalid path"}, 400)
        else:
            self.send_error(404)

    def _api_harnesses(self):
        from frameworks import detect_frameworks
        try:
            cat = self._catalog_state()
            hidden_h = set(cat["hidden"].get("harnesses") or [])
            untracked_h = set(cat.get("untracked_harnesses") or [])
            frameworks = detect_frameworks(custom=self._custom_frameworks())
            lifecycle = {n: i for n, i in frameworks.items() if i.get("lifecycle_only")}
            if os.path.isdir(os.path.expanduser("~/.pi")):
                lifecycle["pi"] = {"display_name": "Pi"}
            result = {}
            for name, info in lifecycle.items():
                if name in hidden_h or name in untracked_h:
                    continue
                st = harness_lifecycle_status(name)
                st["display_name"] = info.get("display_name") or name
                result[name] = st
            # Custom harness config entries always render as cards — every
            # entry in the config file is visible and removable, however it
            # got there (interface or direct file edit).
            customs = self.manager.config.get("custom_frameworks") or {}
            for name, info in customs.items():
                if name in result or name in hidden_h or name in untracked_h:
                    continue
                info = info if isinstance(info, dict) else {}
                result[name] = {
                    "display_name": info.get("display_name") or name,
                    "custom": True,
                    "running": False,
                    "lifecycle": False,
                    "detail": "Config entry — harness files managed by LocalMotion",
                }
            self._json_response(result)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    # ── complete removal (UI pass 4) ─────────────────────────────
    REMOVAL_LOG = Path(__file__).parent / "tools" / "removal-log.txt"

    def _removal_log(self, kind, name, deleted, skipped):
        try:
            os.makedirs(str(self.REMOVAL_LOG.parent), exist_ok=True)
            ts = time.strftime("%Y-%m-%d %H:%M:%S %z")
            with open(self.REMOVAL_LOG, "a") as f:
                f.write(f"[{ts}] {kind} '{name}' COMPLETE removal\n")
                for p in deleted:
                    f.write(f"  deleted: {p}\n")
                for p, why in skipped:
                    f.write(f"  skipped: {p} ({why})\n")
        except Exception:
            pass

    def _safe_delete(self, path, deleted, skipped):
        """Delete one file or directory, but only under an allowed root."""
        try:
            p = os.path.normpath(os.path.expanduser(path))
            home = os.path.expanduser("~") + os.sep
            if not (p.startswith(home) or p.startswith("/Volumes/") or p.startswith("/Applications/")):
                skipped.append((p, "outside allowed roots"))
                return
            if not os.path.lexists(p):
                skipped.append((p, "not present"))
                return
            if os.path.islink(p) or os.path.isfile(p):
                os.unlink(p)
            else:
                shutil.rmtree(p)
            deleted.append(p)
        except Exception as e:
            skipped.append((path, str(e)))

    def _default_install_paths(self, name):
        """Conventional macOS default install locations for a product name."""
        home = os.path.expanduser("~")
        cands = [os.path.join(home, "." + name)]
        for variant in (name, name.capitalize(), name.replace("-", " ")):
            cands.append(os.path.join(home, "Library", "Application Support", variant))
            cands.append(os.path.join("/Applications", variant + ".app"))
        seen, out = set(), []
        for p in cands:
            if p not in seen and os.path.lexists(p):
                seen.add(p)
                out.append(p)
        return out

    def _engine_removal_plan(self, name):
        cfg = self.manager.config["engines"].get(name)
        if not cfg:
            return None
        if not isinstance(cfg, dict):
            cfg = {}
        paths = []
        # Config entry (described, not a file delete here)
        paths.append(f"config entry: {CONFIG_PATH} -> engines.{name}")
        # Known install locations from the start command / env
        start_cmd = cfg.get("start_command") or []
        if not isinstance(start_cmd, list):
            start_cmd = []
        for tok in start_cmd:
            tok = str(tok)
            if tok.startswith("/") and os.path.lexists(os.path.expanduser(tok)):
                paths.append(tok)
        for v in (cfg.get("env") or {}).values():
            if str(v).startswith("/") and os.path.lexists(str(v)):
                paths.append(str(v))
        # Anything LocalMotion itself created for this engine
        hf_root = self._get_download_root()
        try:
            reg = _hf_load_registry()
            for entry in reg.values():
                if entry.get("engine") == name or entry.get("framework") == name:
                    if entry.get("model_dir"):
                        paths.append(entry["model_dir"])
        except Exception:
            pass
        known = [p for p in paths if p.startswith("/")]
        defaults = self._default_install_paths(name)
        all_paths = known + [p for p in defaults if p not in known]
        if all_paths:
            completely = {
                "available": True, "mac_only": True, "reason": "",
                "paths": all_paths, "default_found": all_paths[0], "prompt": False,
            }
        else:
            completely = {
                "available": False, "mac_only": True,
                "reason": f"No default install location found (~/.{name}). Enter a path, browse to it, or cancel. (macOS only)",
                "paths": [], "default_found": None, "prompt": True,
            }
        return {
            "display_name": cfg.get("display_name") or name,
            "from_localmotion": {"paths": paths},
            "completely": completely,
        }

    def _api_browse_list(self, query):
        import urllib.parse
        params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
        path = (params.get("path") or [os.path.expanduser("~")])[0]
        p = os.path.normpath(os.path.expanduser(path))
        allowed = (os.path.expanduser("~"), "/Volumes", "/Applications")
        if not any(p == r or p.startswith(r + "/") for r in allowed):
            self._json_response({"error": "outside allowed roots"}, 403)
            return
        if not os.path.isdir(p):
            self._json_response({"error": "not a directory"}, 404)
            return
        dirs = []
        try:
            for e in sorted(os.scandir(p), key=lambda x: x.name):
                try:
                    if e.is_dir(follow_symlinks=False):
                        dirs.append({"name": e.name, "path": os.path.join(p, e.name)})
                except Exception:
                    pass
        except Exception as ex:
            self._json_response({"error": str(ex)}, 500)
            return
        parent = os.path.dirname(p) if p != "/" else None
        self._json_response({"path": p, "parent": parent, "dirs": dirs})

    def _api_engine_removal_plan(self, name):
        plan = self._engine_removal_plan(name)
        if plan is None:
            self._json_response({"error": f"Engine '{name}' not found"}, 404)
            return
        self._json_response(plan)

    def _api_engine_remove_complete(self, name):
        cfg = self.manager.config["engines"].get(name)
        if not cfg:
            self._json_response({"error": f"Engine '{name}' not found"}, 404)
            return
        body = {}
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            body = {}
        target = str(body.get("target_path") or "").strip()
        deleted, skipped = [], []
        if target:
            self._safe_delete(target, deleted, skipped)
        # Stop the service the app manages (PID-based, never pkill -f)
        try:
            st = self.manager.get_status(name)
            if st.get("status") in ("active", "starting"):
                self.manager.stop(name)
                deleted.append(f"process stopped: {name}")
        except Exception as e:
            skipped.append((f"stop {name}", str(e)))
        # Delete files LocalMotion owns for this engine
        hf_root = self._get_download_root()
        try:
            reg = _hf_load_registry()
            for model_name, entry in list(reg.items()):
                if entry.get("engine") == name or entry.get("framework") == name:
                    model_dir = entry.get("model_dir")
                    if model_dir and str(model_dir).startswith(hf_root):
                        self._safe_delete(model_dir, deleted, skipped)
                    reg.pop(model_name, None)
            _hf_save_registry(reg)
        except Exception as e:
            skipped.append(("hf registry", str(e)))
        # Delete the config entry
        del self.manager.config["engines"][name]
        self._save_config_file()
        self.manager.status_cache.pop(name, None)
        deleted.append(f"config entry: {CONFIG_PATH} -> engines.{name}")
        self._removal_log("engine", name, deleted, skipped)
        self._json_response({"success": True,
            "message": f"Engine '{name}' completely removed",
            "deleted": deleted, "skipped": skipped})

    def _harness_removal_plan(self, name):
        from frameworks import detect_frameworks
        frameworks = detect_frameworks(custom=self._custom_frameworks())
        customs = self.manager.config.get("custom_frameworks") or {}
        if name in customs:
            info = customs[name]
            cfg_path = info.get("config_path")
            paths = [f"config entry: {CONFIG_PATH} -> custom_frameworks.{name}"]
            if cfg_path:
                paths.append(cfg_path)
            return {
                "display_name": info.get("display_name") or name,
                "custom": True,
                "from_localmotion": {"paths": paths},
                "completely": {"available": bool(cfg_path), "reason": "", "paths": [cfg_path] if cfg_path else []},
            }
        if name not in frameworks:
            return None
        info = frameworks[name]
        display = info.get("display_name") or name
        # Known full paths per built-in harness
        if name == "pi":
            defaults = self._default_install_paths(name)
            completely = {
                "available": bool(defaults), "mac_only": True,
                "reason": "", "paths": defaults,
                "default_found": defaults[0] if defaults else None,
                "prompt": not defaults,
            }
            if not defaults:
                completely["reason"] = f"No default install location found (~/.{name}). Enter a path, browse to it, or cancel. (macOS only)"
            return {
                "display_name": display,
                "custom": False,
                "warning": "Pi's files (~/.pi) are shared with your own tooling.",
                "from_localmotion": {"paths": [], "unavailable_reason":
                    "Detected from your system — it has no LocalMotion config entry to remove. Use Completely to remove its files."},
                "completely": completely,
            }
        if name == "openmausbot":
            return {
                "display_name": display,
                "custom": False,
                "from_localmotion": {"paths": [], "unavailable_reason":
                    "OpenMausBot is the app running this assistant — it has no LocalMotion config entry. Remove it with its own uninstaller."},
                "completely": {
                    "available": False,
                    "reason": "OpenMausBot is the app running this assistant — remove it with its own uninstaller",
                    "paths": [],
                },
            }
        # omlx, ollama, and any other detected harness: check the
        # conventional macOS default install locations; if none found,
        # offer enter/browse/cancel (macOS only).
        defaults = self._default_install_paths(name)
        completely = {
            "available": bool(defaults), "mac_only": True,
            "reason": "", "paths": defaults,
            "default_found": defaults[0] if defaults else None,
            "prompt": not defaults,
        }
        if not defaults:
            completely["reason"] = f"No default install location found (~/.{name}). Enter a path, browse to it, or cancel. (macOS only)"
        return {
            "display_name": display,
            "custom": False,
            "from_localmotion": {"paths": [], "unavailable_reason":
                "Detected from your system — it has no LocalMotion config entry to remove. Use Completely to remove its files."},
            "completely": completely,
        }

    def _api_harness_removal_plan(self, name):
        plan = self._harness_removal_plan(name)
        if plan is None:
            self._json_response({"error": f"Harness '{name}' not found"}, 404)
            return
        self._json_response(plan)

    def _api_harness_remove_complete(self, name):
        body = {}
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            body = {}
        target = str(body.get("target_path") or "").strip()
        customs = self.manager.config.get("custom_frameworks") or {}
        deleted, skipped = [], []
        if name in customs:
            info = customs[name]
            cfg_path = info.get("config_path")
            if target:
                self._safe_delete(target, deleted, skipped)
            elif cfg_path:
                self._safe_delete(cfg_path, deleted, skipped)
            del customs[name]
            self._save_config_file()
            deleted.append(f"config entry: {CONFIG_PATH} -> custom_frameworks.{name}")
            self._removal_log("harness", name, deleted, skipped)
            self._json_response({"success": True,
                "message": f"Harness '{name}' completely removed",
                "deleted": deleted, "skipped": skipped})
            return
        # Detected harness (ollama, pi, omlx, ...): require an explicit path,
        # delete it (allowed roots only), then remove from management.
        from frameworks import detect_frameworks
        frameworks = detect_frameworks(custom=self._custom_frameworks())
        if name not in frameworks:
            self._json_response({"error": f"Harness '{name}' not found"}, 404)
            return
        if not target:
            self._json_response({"error": "Completely removal for this harness needs an install path — enter or browse one (macOS only)"}, 400)
            return
        self._safe_delete(target, deleted, skipped)
        # No config list to update: detected harnesses are found on the
        # filesystem, so the card disappears on its own once the files are gone.
        self._removal_log("harness", name, deleted, skipped)
        self._json_response({"success": True,
            "message": f"Harness '{name}' completely removed",
            "deleted": deleted, "skipped": skipped})

    def _api_harness_status(self, name):
        self._json_response(harness_lifecycle_status(name))

    def _api_harness_action(self, name, action):
        result = harness_lifecycle_action(name, action)
        self._json_response(result, 200 if result.get("success") else 400)

    def _api_add_model(self, framework_name, model_name):
        from frameworks import add_model_to_framework
        try:
            # Read request body for model path
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
            model_path = ""
            engine_name = None
            if body:
                try:
                    data = json.loads(body)
                    model_path = data.get("path", "")
                    engine_name = data.get("engine")
                except Exception:
                    pass
            result = add_model_to_framework(framework_name, model_name, model_path, engine_name, custom=self._custom_frameworks())
            if result["success"]:
                self._json_response(result)
            else:
                self._json_response(result, 400)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def do_DELETE(self):
        if self.path.startswith("/api/engines/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "engines" and parts[3] == "models" and parts[5] == "modelfile":
                self._api_delete_modelfile(parts[2], parts[4])
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "engines":
                self._api_delete_engine(parts[2])
            else:
                self._json_response({"error": "Invalid path"}, 400)
        elif self.path.startswith("/api/frameworks/"):
            parts = self.path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "frameworks" and parts[3] == "models":
                self._api_remove_model(parts[2], parts[4])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "frameworks" and parts[2] == "custom":
                self._api_remove_custom_framework(parts[3])
            else:
                self._json_response({"error": "Invalid path"}, 400)
        else:
            self.send_error(404)

    def do_PUT(self):
        parts = self.path.strip("/").split("/")
        if self.path == "/api/settings":
            self._api_put_settings()
        elif len(parts) == 3 and parts[0] == "api" and parts[1] == "engines":
            self._api_update_engine(parts[2])
        elif len(parts) == 6 and parts[0] == "api" and parts[1] == "frameworks" and parts[3] == "models" and parts[5] == "settings":
            self._api_update_framework_model_settings(parts[2], parts[4])
        else:
            self.send_error(404)

    # ── shared helpers ──────────────────────────────────────────
    def _read_body(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
        try:
            return json.loads(body) if body else {}
        except Exception:
            return {}

    def _save_config_file(self):
        with open(CONFIG_PATH, "w") as f:
            json.dump(self.manager.config, f, indent=2)
            f.write("\n")

    def _get_download_root(self):
        try:
            root = (self.manager.config.get("settings") or {}).get("hf_download_root")
            return root or HF_MODELS_ROOT
        except Exception:
            return HF_MODELS_ROOT

    # ── settings: model download location (item 1) ─────────────
    def _api_get_settings(self):
        self._json_response({"hf_download_root": self._get_download_root()})

    def _api_put_settings(self):
        try:
            data = self._read_body()
            root = str(data.get("hf_download_root") or "").strip()
            if not root:
                self._json_response({"error": "hf_download_root is required"}, 400)
                return
            if not os.path.isabs(root):
                self._json_response({"error": "hf_download_root must be an absolute path"}, 400)
                return
            root = os.path.normpath(root)
            # Ian's standing rule: model downloads live on the external volume, never the internal disk.
            if not root.startswith("/Volumes/"):
                self._json_response({"error": "download location must be under /Volumes/ (model downloads never go to the internal disk)"}, 400)
                return
            try:
                os.makedirs(root, exist_ok=True)
            except Exception as e:
                self._json_response({"error": f"cannot use {root}: {e}"}, 400)
                return
            self.manager.config.setdefault("settings", {})["hf_download_root"] = root
            self._save_config_file()
            self._json_response({"success": True, "hf_download_root": root})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    # ── engine CRUD (items 5, 7) ────────────────────────────────
    ENGINE_CONFIG_FIELDS = ("display_name", "start_command", "stop_command", "status_port",
                            "process_name", "model_command", "model_parse",
                            "prefer_running_model", "exclude_patterns", "env")

    def _api_create_engine(self):
        try:
            data = self._read_body()
            name = str(data.get("name") or "").strip()
            if not re.match(r"^[a-z0-9][a-z0-9_-]*$", name):
                self._json_response({"error": "engine name must be lowercase letters, digits, '-' or '_'"}, 400)
                return
            if name in self.manager.config["engines"]:
                self._json_response({"error": f"Engine '{name}' already exists"}, 400)
                return
            cfg = {k: data[k] for k in self.ENGINE_CONFIG_FIELDS if k in data}
            sc = cfg.get("start_command")
            if not isinstance(sc, list) or not sc:
                self._json_response({"error": "start_command (non-empty list) is required"}, 400)
                return
            self.manager.config["engines"][name] = cfg
            self._save_config_file()
            self.manager.status_cache.pop(name, None)
            self._json_response({"success": True, "name": name, "engine": cfg})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_update_engine(self, name):
        try:
            if name not in self.manager.config["engines"]:
                self._json_response({"error": f"Engine '{name}' not found"}, 404)
                return
            data = self._read_body()
            updated = {k: data[k] for k in self.ENGINE_CONFIG_FIELDS if k in data}
            if not updated:
                self._json_response({"error": "no valid fields to update"}, 400)
                return
            if "start_command" in updated and (not isinstance(updated["start_command"], list) or not updated["start_command"]):
                self._json_response({"error": "start_command must be a non-empty list"}, 400)
                return
            self.manager.config["engines"][name].update(updated)
            self._save_config_file()
            self.manager.status_cache.pop(name, None)
            self._json_response({"success": True, "name": name, "engine": self.manager.config["engines"][name]})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_delete_engine(self, name):
        try:
            if name not in self.manager.config["engines"]:
                self._json_response({"error": f"Engine '{name}' not found"}, 404)
                return
            try:
                st = self.manager.get_status(name)
                if st.get("status") in ("active", "starting"):
                    self.manager.stop(name)  # PID-based, never pkill -f
            except Exception:
                pass
            del self.manager.config["engines"][name]
            self._save_config_file()
            self.manager.status_cache.pop(name, None)
            self._json_response({"success": True, "message": f"Engine '{name}' removed"})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    # ── detection catalog (Detection & Tracking UI) ──────────────
    def _catalog_state(self):
        """Get/create settings.catalog with all keys present."""
        cat = self.manager.config.setdefault("settings", {}).setdefault("catalog", {})
        cat.setdefault("hidden", {}).setdefault("engines", [])
        cat.setdefault("hidden", {}).setdefault("harnesses", [])
        cat.setdefault("untracked_harnesses", [])
        cat.setdefault("custom_locations", {})
        cat.setdefault("stashed", {})
        return cat

    def _engine_detected(self, name, cfg):
        """(detected, detail) — process scan, port, PATH binary, app, custom location."""
        import shutil
        preset = next((x for x in _KNOWN_ENGINES if x["name"] == name), {})
        pname = cfg.get("process_name") or preset.get("process_name") or ""
        try:
            result = subprocess.run(["ps", "-axo", "pid,command"],
                                    capture_output=True, text=True, timeout=5)
            if pname and result.returncode == 0:
                for line in result.stdout.split("\n")[1:]:
                    parts = line.strip().split()
                    if len(parts) < 2:
                        continue
                    argv0 = parts[1]
                    if os.path.basename(argv0) == pname or f"/{pname}/" in argv0:
                        return True, "process '%s' (pid %s)" % (pname, parts[0])
        except Exception:
            pass
        port = cfg.get("status_port")
        if port:
            try:
                if self.manager.check_port(port):
                    return True, "port %s listening" % port
            except Exception:
                pass
        binary = cfg.get("detect_binary") or preset.get("detect_binary") or (pname or None)
        if binary and shutil.which(binary):
            return True, "binary '%s' on PATH" % binary
        app = cfg.get("detect_app") or preset.get("detect_app")
        if app and os.path.isdir(app):
            return True, "app installed: %s" % app
        loc = (self._catalog_state().get("custom_locations") or {}).get(name)
        if loc and os.path.lexists(os.path.expanduser(loc)):
            return True, "custom location: %s" % loc
        return False, "not detected"

    def _harness_detected(self, info):
        """(detected, detail) for a known harness."""
        import shutil
        d = info.get("detect_dir")
        if d and os.path.isdir(os.path.expanduser(d)):
            return True, "%s exists" % d
        a = info.get("detect_app")
        if a and os.path.isdir(a):
            return True, "app installed: %s" % a
        b = info.get("detect_binary")
        if b and shutil.which(b):
            return True, "binary '%s' on PATH" % b
        cp = info.get("config_path")
        if cp and os.path.lexists(os.path.expanduser(cp)):
            return True, "config: %s" % cp
        return False, "not detected"

    def _api_catalog(self):
        cat = self._catalog_state()
        hidden_e = set(cat["hidden"].get("engines") or [])
        hidden_h = set(cat["hidden"].get("harnesses") or [])
        untracked_h = set(cat.get("untracked_harnesses") or [])
        customs = self.manager.config.get("custom_frameworks") or {}
        stashed = cat.get("stashed") or {}
        locs = cat.get("custom_locations") or {}

        engines = []
        seen = set()
        for name, cfg in self.manager.config["engines"].items():
            seen.add(name)
            det, detail = self._engine_detected(name, cfg)
            engines.append({"name": name,
                            "display_name": (cfg.get("display_name") if isinstance(cfg, dict) else None) or name,
                            "tracked": True, "detected": det, "detected_detail": detail,
                            "hidden": name in hidden_e, "custom_location": locs.get(name),
                            "preset": any(pr["name"] == name for pr in _KNOWN_ENGINES),
                            "stashed": name in stashed})
        for pr in _KNOWN_ENGINES:
            if pr["name"] in seen:
                continue
            det, detail = self._engine_detected(pr["name"], pr)
            engines.append({"name": pr["name"], "display_name": pr["display_name"],
                            "tracked": False, "detected": det, "detected_detail": detail,
                            "hidden": pr["name"] in hidden_e, "custom_location": locs.get(pr["name"]),
                            "preset": True, "stashed": pr["name"] in stashed})
        # Stashed configs of untracked non-preset engines stay reachable in
        # the catalog so they can be re-tracked (settings kept).
        for name, cfg in (cat.get("stashed") or {}).items():
            if name in seen:
                continue
            seen.add(name)
            det, detail = self._engine_detected(name, cfg if isinstance(cfg, dict) else {})
            engines.append({"name": name,
                            "display_name": (cfg.get("display_name") if isinstance(cfg, dict) else None) or name,
                            "tracked": False, "detected": det, "detected_detail": detail,
                            "hidden": name in hidden_e, "custom_location": locs.get(name),
                            "preset": False, "stashed": True})
        engines.sort(key=lambda e: (not e["tracked"], e["hidden"], e["name"]))

        harnesses = []
        seen_h = set()
        for info in _KNOWN_HARNESSES:
            name = info["name"]
            seen_h.add(name)
            det, detail = self._harness_detected(info)
            is_custom = name in customs
            tracked = (is_custom or det) and name not in untracked_h
            harnesses.append({"name": name, "display_name": info.get("display_name") or name,
                              "tracked": tracked, "detected": det, "detected_detail": detail,
                              "hidden": name in hidden_h, "custom": is_custom,
                              "untracked": name in untracked_h,
                              "config_path": info.get("config_path")})
        for name, info in customs.items():
            if name in seen_h:
                continue
            info = info if isinstance(info, dict) else {}
            cp = info.get("config_path")
            det = bool(cp and os.path.lexists(os.path.expanduser(cp)))
            harnesses.append({"name": name, "display_name": info.get("display_name") or name,
                              "tracked": True, "detected": det,
                              "detected_detail": ("config: %s" % cp) if det else "config path missing",
                              "hidden": name in hidden_h, "custom": True, "untracked": False,
                              "config_path": cp})
        harnesses.sort(key=lambda h: (not h["tracked"], h["hidden"], h["name"]))

        self._json_response({"engines": engines, "harnesses": harnesses})

    def _api_catalog_action(self):
        data = self._read_body()
        kind = data.get("kind")
        name = str(data.get("name") or "").strip()
        action = str(data.get("action") or "").strip()
        location = data.get("location")
        if kind not in ("engine", "harness") or not name or not action:
            self._json_response({"error": "kind, name and action are required"}, 400)
            return
        cat = self._catalog_state()

        if action == "point":
            if not location or not os.path.isabs(str(location)):
                self._json_response({"error": "location must be an absolute path"}, 400)
                return
            cat["custom_locations"][name] = os.path.normpath(str(location))
            self._save_config_file()
            self._json_response({"success": True, "name": name,
                                 "location": cat["custom_locations"][name]})
            return

        if kind == "engine":
            if action == "hide":
                h = cat["hidden"]["engines"]
                if name not in h:
                    h.append(name)
                self._save_config_file()
                self._json_response({"success": True, "hidden": True})
            elif action == "unhide":
                h = cat["hidden"]["engines"]
                if name in h:
                    h.remove(name)
                self._save_config_file()
                self._json_response({"success": True, "hidden": False})
            elif action == "untrack":
                # Stop tracking WITHOUT stopping the engine — it may be serving
                # live sessions. Config is stashed so retrack restores it.
                cfg = self.manager.config["engines"].pop(name, None)
                if cfg is not None:
                    cat["stashed"][name] = cfg
                self.manager.status_cache.pop(name, None)
                self._save_config_file()
                self._json_response({"success": True, "tracked": False,
                                     "stashed": cfg is not None})
            elif action == "track":
                if name in self.manager.config["engines"]:
                    self._json_response({"error": "engine already tracked"}, 400)
                    return
                cfg = dict(cat["stashed"].get(name) or {})
                if not cfg:
                    pr = next((x for x in _KNOWN_ENGINES if x["name"] == name), None)
                    if not pr:
                        self._json_response(
                            {"error": "unknown engine '%s' — no preset and no stashed config" % name}, 404)
                        return
                    cfg = {k: v for k, v in pr.items()
                           if k not in ("display_name", "detect_binary", "detect_app")}
                loc = cat["custom_locations"].get(name)
                sc = cfg.get("start_command")
                if loc and isinstance(sc, list) and sc and not str(sc[0]).startswith("/"):
                    sc[0] = loc
                cfg.setdefault("display_name", name)
                self.manager.config["engines"][name] = cfg
                cat["stashed"].pop(name, None)
                self.manager.status_cache.pop(name, None)
                self._save_config_file()
                self._json_response({"success": True, "tracked": True, "engine": cfg})
            else:
                self._json_response({"error": "unknown action '%s'" % action}, 400)
            return

        # harness
        if action == "hide":
            h = cat["hidden"]["harnesses"]
            if name not in h:
                h.append(name)
            self._save_config_file()
            self._json_response({"success": True, "hidden": True})
        elif action == "unhide":
            h = cat["hidden"]["harnesses"]
            if name in h:
                h.remove(name)
            self._save_config_file()
            self._json_response({"success": True, "hidden": False})
        elif action == "untrack":
            u = cat["untracked_harnesses"]
            if name not in u:
                u.append(name)
            self._save_config_file()
            self._json_response({"success": True, "tracked": False})
        elif action == "retrack":
            u = cat["untracked_harnesses"]
            if name in u:
                u.remove(name)
            self._save_config_file()
            self._json_response({"success": True, "tracked": True})
        else:
            self._json_response({"error": "unknown action '%s'" % action}, 400)

    # ── custom harnesses (items 8, 9) ───────────────────────────
    def _api_add_custom_framework(self):
        try:
            data = self._read_body()
            name = str(data.get("name") or "").strip()
            display = str(data.get("display_name") or name).strip()
            config_path = str(data.get("config_path") or "").strip()
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]*$", name):
                self._json_response({"error": "harness name must be letters, digits, '-' or '_'"}, 400)
                return
            if not config_path or not os.path.isabs(config_path):
                self._json_response({"error": "config_path (absolute path to the harness config file) is required"}, 400)
                return
            customs = self.manager.config.setdefault("custom_frameworks", {})
            if name in customs:
                self._json_response({"error": f"Harness '{name}' already exists"}, 400)
                return
            customs[name] = {"display_name": display, "config_path": os.path.normpath(config_path)}
            self._save_config_file()
            self._json_response({"success": True, "name": name, "framework": customs[name]})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_remove_custom_framework(self, name):
        try:
            customs = self.manager.config.get("custom_frameworks") or {}
            if name not in customs:
                self._json_response({"error": f"Harness '{name}' not found"}, 404)
                return
            del customs[name]
            self._save_config_file()
            self._json_response({"success": True, "message": f"Harness '{name}' removed (config file untouched)"})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    # ── per-model harness settings (item 11) ────────────────────
    def _custom_frameworks(self):
        return self.manager.config.get("custom_frameworks") or None

    def _api_framework_model_settings(self, fw_name, model_name):
        try:
            from frameworks import detect_frameworks, get_framework_model_settings
            frameworks = detect_frameworks(custom=self._custom_frameworks())
            if fw_name not in frameworks:
                self._json_response({"error": "Framework not found"}, 404)
                return
            result = get_framework_model_settings(fw_name, frameworks[fw_name]["config_path"], model_name)
            self._json_response(result, 200 if result.get("success") else 404)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_update_framework_model_settings(self, fw_name, model_name):
        try:
            data = self._read_body()
            content = data.get("content")
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except Exception:
                    self._json_response({"error": "content is not valid JSON"}, 400)
                    return
            if not isinstance(content, dict):
                self._json_response({"error": "content must be a JSON object"}, 400)
                return
            from frameworks import detect_frameworks, set_framework_model_settings
            frameworks = detect_frameworks(custom=self._custom_frameworks())
            if fw_name not in frameworks:
                self._json_response({"error": "Framework not found"}, 404)
                return
            result = set_framework_model_settings(fw_name, frameworks[fw_name]["config_path"], model_name, content)
            self._json_response(result, 200 if result.get("success") else 400)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_remove_model(self, framework_name, model_name):
        from frameworks import remove_model_from_framework
        try:
            engine_name = None
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
            if body:
                try:
                    engine_name = json.loads(body).get("engine")
                except Exception:
                    pass
            result = remove_model_from_framework(framework_name, model_name, engine_name, custom=self._custom_frameworks())
            if result["success"]:
                self._json_response(result)
            else:
                self._json_response(result, 400)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _modelfile_path(self, engine_name, model_name):
        """Resolve the per-model Modelfile path (one file per model)."""
        import re
        safe_engine = re.sub(r"[^A-Za-z0-9._-]", "_", engine_name)
        safe_model = re.sub(r"[^A-Za-z0-9._-]", "_", model_name)
        base = os.path.expanduser("~/.engine-manager/modelfiles")
        return os.path.join(base, safe_engine, safe_model + ".Modelfile")

    def _api_model_modelfile(self, engine_name, model_name):
        """Get the Modelfile content for this specific model."""
        try:
            path = self._modelfile_path(engine_name, model_name)
            if os.path.isfile(path):
                with open(path) as f:
                    self._json_response({"success": True, "content": f.read()})
            else:
                self._json_response({"success": True, "content": ""})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_update_modelfile(self, engine_name, model_name):
        """Create or update the Modelfile for this specific model (no new model)."""
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
            data = json.loads(body) if body else {}
            content = data.get("content", "")

            path = self._modelfile_path(engine_name, model_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
            self._json_response({"success": True, "message": "Model file saved", "path": path})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_delete_modelfile(self, engine_name, model_name):
        """Delete the Modelfile for this specific model."""
        try:
            path = self._modelfile_path(engine_name, model_name)
            if os.path.isfile(path):
                os.unlink(path)
                self._json_response({"success": True, "message": "Model file deleted"})
            else:
                self._json_response({"success": True, "message": "No Modelfile found"})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_hf_search_browse(self, browse=False):
        import urllib.parse
        import hf_client
        try:
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            if browse:
                library = params.get("library", ["gguf"])[0]
                sort = params.get("sort", ["downloads"])[0]
                limit = int(params.get("limit", ["50"])[0])
                models = hf_client.search_models("", library=library, sort=sort, limit=limit)
                # Browse: use trending-ish ordering; keep it simple
                self._json_response({"models": models, "library": library})
            else:
                query = params.get("search", [""])[0]
                library = params.get("library", [""])[0] or None
                sort = params.get("sort", ["downloads"])[0]
                limit = int(params.get("limit", ["20"])[0])
                models = hf_client.search_models(query, library=library, sort=sort, limit=limit) if query else []
                self._json_response({"models": models})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_hf_model_detail(self, model_id):
        import hf_client
        try:
            details = hf_client.get_model_details(model_id)
            self._json_response(details)
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_hf_downloaded(self):
        registry = _hf_load_registry()
        out = []
        for name, meta in registry.items():
            out.append({"name": name, **meta})
        out.sort(key=lambda m: m.get("created_at", 0), reverse=True)
        self._json_response({"models": out})

    def _api_hf_download(self):
        import hf_client
        import threading
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
            data = json.loads(body) if body else {}
            model_id = data.get("model_id", "").strip()
            filename = data.get("filename", "").strip()
            framework = data.get("framework", "ollama").strip()
            overrides = data.get("overrides") or {}
            if not model_id or not filename:
                self._json_response({"error": "model_id and filename are required"}, 400)
                return
            # Validate the file exists on the hub (cheap API call)
            details = hf_client.get_model_details(model_id)
            valid = {f["rfilename"] for f in details.get("files", [])}
            if filename not in valid:
                self._json_response({"error": f"file '{filename}' not found in model"}, 400)
                return
            total_size = next((f.get("size") for f in details.get("files", []) if f["rfilename"] == filename), None)
            download_root = self._get_download_root()
            if total_size:
                free = shutil.disk_usage(download_root).free
                if total_size > free:
                    self._json_response({"error": f"not enough disk space ({hf_client.format_bytes(total_size)} needed, {hf_client.format_bytes(free)} free)"}, 400)
                    return
            job_id = _hf_new_job({"model_id": model_id, "filename": filename, "framework": framework})
            thread = threading.Thread(
                target=_hf_download_worker,
                args=(job_id, model_id, filename, framework, overrides, download_root),
                daemon=True,
            )
            thread.start()
            self._json_response({"success": True, "job_id": job_id, "model_id": model_id, "filename": filename, "size": total_size})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _api_hf_delete(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
            data = json.loads(body) if body else {}
            model_name = data.get("model_name", "").strip()
            if not model_name:
                self._json_response({"error": "model_name is required"}, 400)
                return
            registry = _hf_load_registry()
            meta = registry.pop(model_name, None)
            if not meta:
                self._json_response({"error": "model not found in registry"}, 404)
                return
            bytes_freed = 0
            framework = meta.get("framework")
            # Remove framework registrations
            import frameworks as fw
            try:
                if framework == "ollama":
                    fw.remove_model_from_framework("ollama", model_name)
                elif framework in ("pi", "omlx"):
                    fw.remove_model_from_framework(framework, model_name, engine_name="ollama")
            except Exception as e:
                pass
            # Delete files
            model_dir = meta.get("model_dir")
            if model_dir and os.path.isdir(model_dir):
                for root, dirs, files in os.walk(model_dir):
                    for f in files:
                        try:
                            p = os.path.join(root, f)
                            bytes_freed += os.path.getsize(p)
                        except OSError:
                            pass
                shutil.rmtree(model_dir, ignore_errors=True)
            _hf_save_registry(registry)
            self._json_response({"success": True, "message": f"Deleted '{model_name}'", "bytes_freed": bytes_freed})
        except Exception as e:
            self._json_response({"error": str(e)}, 500)

    def _parse_ollama_params(self, output):
        """Parse ollama show output to extract parameters."""
        lines = output.split("\n")
        params = []
        in_params = False
        for line in lines:
            if "parameters" in line.lower():
                in_params = True
                continue
            if in_params:
                if line.strip() == "" or not line.startswith(" "):
                    break
                params.append(line)
        return "\n".join(params) if params else output

    def log_message(self, fmt, *args):
        pass


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LocalMotion — Know You Can</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='16' fill='%230d1526'/%3E%3Cpath d='M22 19 H37 C45 19 51.5 24.5 53.5 32.5 L54.6 37 C55.3 39.9 53.2 42.5 50.2 42.5 H22 C19.2 42.5 17 40.3 17 37.5 V24 C17 21.2 19.2 19 22 19 Z' fill='%2338bdf8'/%3E%3Ccircle cx='48.5' cy='36.5' r='2.6' fill='%23fbbf24'/%3E%3Cline x1='12' y1='54' x2='52' y2='54' stroke='%235d6d89' stroke-width='3' stroke-linecap='round'/%3E%3C/svg%3E">
<meta name="theme-color" content="#0b1220">
<style>
  :root {
    /* LocalMotion — locomotive night: deep blue base, electric-rail cyan,
       brass headlight accent ("I think I can, I think I can"). */
    --bg-primary: #0b1220;
    --bg-secondary: #121c30;
    --bg-card: #16233c;
    --bg-card-hover: #1d2e4d;
    --border: #263652;
    --border-active: #3d5a8a;
    --text-primary: #eaeef6;
    --text-secondary: #97a5bf;
    --text-muted: #61708c;
    --silver: #c6d0e0;
    --ice: #6ee7f0;
    --sky: #38bdf8;
    --sky-dim: #14395c;
    --brass: #f59e0b;
    --green: #34d399;
    --green-dim: #06402f;
    --red: #f87171;
    --red-dim: #451212;
    --yellow: #fbbf24;
    --yellow-dim: #3b2a08;
    --btn-start: #0e7490;
    --btn-stop: #dc2626;
    --btn-restart: #475569;
  }

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg-primary);
    color: var(--text-primary);
    min-height: 100vh;
    padding: 2rem;
  }

  .header {
    text-align: center;
    margin-bottom: 3rem;
    padding-bottom: 1.5rem;
    border-bottom: 1px solid var(--border);
  }

  .header h1 {
    font-size: 2rem;
    font-weight: 700;
    background: linear-gradient(135deg, #a8c8e8, #60a5fa);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    background-clip: text;
    margin-bottom: 0.5rem;
  }

  .header p { color: var(--silver); font-size: 0.95rem; }

  .status-bar {
    display: flex;
    justify-content: center;
    gap: 2rem;
    margin-top: 1rem;
    font-size: 0.85rem;
    color: var(--text-muted);
  }

  .status-bar span { display: flex; align-items: center; gap: 0.4rem; }
  .status-bar .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .status-bar .dot.green { background: var(--ice); box-shadow: 0 0 6px var(--ice); }
  .status-bar .dot.red { background: var(--red); box-shadow: 0 0 6px var(--red); }
  .status-bar .dot.yellow { background: var(--sky); box-shadow: 0 0 6px var(--sky); }

  .engines-grid {
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 1rem;
    max-width: 1600px;
    margin: 0 auto;
  }

  @media (max-width: 1400px) {
    .engines-grid { grid-template-columns: repeat(3, 1fr); }
  }

  @media (max-width: 900px) {
    .engines-grid { grid-template-columns: repeat(2, 1fr); }
  }

  .engine-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 1.5rem;
    /* explicit list: never animate transform/width/top/left, or masonry re-renders fly cards in from the corner */
    transition: background-color 0.2s ease, border-color 0.2s ease, box-shadow 0.2s ease, opacity 0.2s ease;
  }

  .engine-card:hover {
    background: var(--bg-card-hover);
    border-color: var(--border-active);
  }

  .engine-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 1rem;
  }

  .engine-name {
    font-size: 1.25rem;
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  .status-indicator {
    width: 12px;
    height: 12px;
    border-radius: 50%;
    display: inline-block;
    transition: all 0.3s ease;
  }

  .status-indicator.active { background: var(--ice); box-shadow: 0 0 10px var(--ice), 0 0 20px var(--sky-dim); }
  .status-indicator.inactive { background: var(--red); box-shadow: 0 0 8px var(--red); }
  .status-indicator.starting {
    background: var(--yellow); box-shadow: 0 0 8px var(--yellow);
    animation: pulse 1.5s infinite;
  }
  .status-indicator.unknown { background: var(--text-muted); }
  .status-indicator.error { background: var(--red); box-shadow: 0 0 8px var(--red), 0 0 18px var(--red); animation: pulse 1.2s infinite; }

  .engine-card.error-card { border-color: var(--red); box-shadow: 0 0 14px rgba(248, 113, 113, 0.28); }

  .error-badge {
    display: inline-flex; align-items: center; justify-content: center;
    background: var(--red); color: #1a0505; border-radius: 4px;
    padding: 0 0.32rem; font-weight: 800; font-size: 0.68rem; line-height: 1.3;
  }

  .engine-error-banner {
    display: flex; gap: 0.5rem; align-items: flex-start;
    background: var(--red-dim); border: 1px solid var(--red); border-radius: 8px;
    padding: 0.5rem 0.7rem; margin: 0.4rem 0; color: var(--red);
    font-size: 0.78rem; line-height: 1.35; word-break: break-word;
  }

  .engine-card.active-card {
    border-color: var(--sky-dim);
    box-shadow: 0 0 12px var(--sky-dim);
  }

  @keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.4; }
  }

  .engine-status { font-size: 0.85rem; color: var(--silver); text-transform: capitalize; }

  .engine-actions { display: flex; gap: 0.5rem; margin-bottom: 1.25rem; }

  .btn {
    padding: 0.5rem 1rem;
    border: none;
    border-radius: 6px;
    font-size: 0.85rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s ease;
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }

  .btn:disabled { opacity: 0.4; cursor: not-allowed; }
  .btn-start { background: var(--btn-start); color: white; }
  .btn-start:hover:not(:disabled) { background: #0c5f77; }
  .btn-stop { background: var(--btn-stop); color: white; }
  .btn-stop:hover:not(:disabled) { background: #b91c1c; }
  .btn-restart { background: var(--btn-restart); color: white; }
  .btn-restart:hover:not(:disabled) { background: #556b8d; }

  .models-section { border-top: 1px solid var(--border); padding-top: 1rem; }
  .models-title {
    font-size: 0.85rem;
    color: var(--text-secondary);
    margin-bottom: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }
  .models-list { display: flex; flex-direction: column; gap: 0.5rem; max-height: 220px; overflow-y: auto; scrollbar-width: none; -ms-overflow-style: none; }
  .models-list::-webkit-scrollbar { display: none; }
  .model-item {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.5rem 0.75rem;
    background: var(--bg-secondary);
    border-radius: 6px;
    font-size: 0.9rem;
  }

  .model-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .model-dot.available { background: var(--text-muted); }
  .model-dot.unloaded { background: var(--text-muted); opacity: 0.5; }
  .model-dot.error { background: var(--red); }
  .model-dot.warming { background: var(--yellow); animation: pulse 1.5s infinite; }
  .model-dot.loaded { background: var(--ice); box-shadow: 0 0 6px var(--ice); }

  .model-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .model-dot.available { background: var(--text-muted); }
  .model-dot.unloaded { background: var(--text-muted); opacity: 0.5; }
  .model-dot.error { background: var(--red); }
  .model-dot.warming { background: var(--yellow); animation: pulse 1.5s infinite; }
  .model-dot.loaded { background: var(--ice); box-shadow: 0 0 6px var(--ice); }
  .model-name { flex: 1; }
  .model-size { color: var(--text-secondary); font-size: 0.8rem; }
  .model-time { color: var(--text-muted); font-size: 0.8rem; }
  .toast {
    position: fixed;
    bottom: 2rem;
    right: 2rem;
    padding: 1rem 1.5rem;
    border-radius: 8px;
    font-size: 0.9rem;
    z-index: 1000;
    opacity: 0;
    transform: translateY(10px);
    transition: all 0.3s ease;
    pointer-events: none;
  }

  .toast.show { opacity: 1; transform: translateY(0); }
  .toast.success { background: var(--green-dim); border: 1px solid var(--green); color: var(--green); }
  .toast.error { background: var(--red-dim); border: 1px solid var(--red); color: var(--red); }

  @media (max-width: 768px) {
    body { padding: 1rem; }
    .engines-grid { grid-template-columns: 1fr; }
    .engine-actions { flex-wrap: wrap; }
  }

  .modal-overlay {
    display: none;
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.7);
    z-index: 1000;
    justify-content: center;
    align-items: center;
  }
  .modal-overlay.show {
    display: flex;
  }
  .modal-box {
    background: var(--bg-card);
    border: 1px solid var(--border-active);
    border-radius: 12px;
    width: 500px;
    max-width: 90%;
    max-height: 80%;
    overflow-y: auto;
    box-shadow: 0 0 30px var(--sky-dim);
  }
  .modal-header {
    padding: 1rem 1.5rem;
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .modal-title {
    font-size: 1.1rem;
    font-weight: 600;
    color: var(--text-primary);
  }
  .modal-subtitle {
    font-size: 0.8rem;
    color: var(--text-muted);
    margin-top: 0.25rem;
  }
  .modal-body {
    padding: 1.5rem;
  }
  .modal-footer {
    padding: 1rem 1.5rem;
    border-top: 1px solid var(--border);
    text-align: right;
  }

  .hf-card { background: var(--bg-secondary); border: 1px solid var(--border); border-radius: 8px; padding: 0.75rem 1rem; margin-bottom: 0.5rem; cursor: pointer; transition: border-color 0.15s; }
  .hf-card:hover { border-color: var(--ice); }
  .hf-card-name { font-weight: 600; color: var(--text-primary); font-size: 0.95rem; }
  .hf-card-meta { display: flex; gap: 0.75rem; color: var(--text-muted); font-size: 0.8rem; margin-top: 0.35rem; flex-wrap: wrap; }
  .hf-card-tags { display: flex; gap: 0.35rem; margin-top: 0.4rem; flex-wrap: wrap; }
  .hf-tag { background: var(--bg-tertiary, #1c2430); color: var(--text-muted); border-radius: 4px; padding: 0.1rem 0.45rem; font-size: 0.7rem; }
  .hf-file-row { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; padding: 0.4rem 0.6rem; background: var(--bg-primary); border: 1px solid var(--border); border-radius: 6px; margin-bottom: 0.35rem; }
  .hf-file-name { font-family: monospace; font-size: 0.8rem; color: var(--text-primary); word-break: break-all; }
  .hf-progress-wrap { margin-top: 0.75rem; }
  .hf-progress-bar { height: 10px; background: var(--bg-primary); border-radius: 5px; overflow: hidden; border: 1px solid var(--border); }
  .hf-progress-fill { height: 100%; background: linear-gradient(90deg, #22d3ee, #3b82f6); width: 0%; transition: width 0.3s; }
  .hf-progress-text { color: var(--text-muted); font-size: 0.75rem; margin-top: 0.35rem; }
  .hf-downloaded-item { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; background: var(--bg-secondary); border: 1px solid var(--border); border-radius: 8px; padding: 0.5rem 0.75rem; margin-bottom: 0.4rem; }
  .hf-input { flex: 1; padding: 0.45rem 0.6rem; background: var(--bg-primary); border: 1px solid var(--border); border-radius: 6px; color: var(--text-primary); font-size: 0.85rem; }
  .hf-modal-box { max-width: 720px; max-height: 85vh; }
  .hf-section-title { color: var(--ice); font-size: 0.95rem; margin: 0.75rem 0 0.4rem; }
  .hf-scroll { max-height: 220px; overflow-y: auto; }

  /* ── LocalMotion brand lockup ───────────────────────────── */
  .header { padding-bottom: 1.75rem; }
  .brand-lockup { display: flex; align-items: center; justify-content: center; gap: 1.1rem; }
  .brand-logo { width: 64px; height: 64px; flex-shrink: 0; filter: drop-shadow(0 0 14px rgba(56, 189, 248, 0.35)); }
  .brand-logo svg { width: 100%; height: 100%; display: block; }
  .brand-text { text-align: left; }
  .brand-word {
    font-size: 2.3rem; font-weight: 800; letter-spacing: -0.02em; line-height: 1.05;
    background: linear-gradient(120deg, #7dd3fc 0%, #38bdf8 55%, #6366f1 100%);
    -webkit-background-clip: text; -webkit-text-fill-color: transparent; background-clip: text;
  }
  .brand-word .motion {
    background: linear-gradient(120deg, #fbbf24, #f59e0b);
    -webkit-background-clip: text; -webkit-text-fill-color: transparent; background-clip: text;
  }
  .brand-tagline {
    margin-top: 0.35rem; font-size: 0.78rem; font-weight: 600;
    letter-spacing: 0.38em; text-transform: uppercase; color: var(--silver);
  }
  .brand-sub { color: var(--text-secondary); font-size: 0.95rem; margin-top: 0.9rem; }
  .header-actions { display: flex; gap: 0.5rem; justify-content: center; margin-top: 1.1rem; flex-wrap: wrap; }

  /* ── Onboarding hint: let your agent do the setup ───────── */
  .onboard {
    max-width: 860px; margin: 1.25rem auto 0; display: flex; align-items: center; gap: 0.75rem;
    background: linear-gradient(90deg, rgba(56, 189, 248, 0.08), rgba(251, 191, 36, 0.05));
    border: 1px solid var(--border); border-left: 3px solid var(--sky);
    border-radius: 10px; padding: 0.7rem 1rem; font-size: 0.85rem; color: var(--text-secondary);
    text-align: left;
  }
  .onboard code {
    background: var(--bg-secondary); border: 1px solid var(--border); border-radius: 5px;
    padding: 0.1rem 0.4rem; font-size: 0.78rem; color: var(--ice); word-break: break-all;
  }
  .onboard-icon { font-size: 1.25rem; flex-shrink: 0; }
  .onboard-dismiss {
    margin-left: auto; flex-shrink: 0; background: transparent; border: 1px solid var(--border);
    color: var(--text-muted); border-radius: 6px; padding: 0.3rem 0.75rem; font-size: 0.75rem; cursor: pointer;
  }
  .onboard-dismiss:hover { color: var(--text-primary); border-color: var(--border-active); }

  /* ── Mobile: phones ride along too ──────────────────────── */
  @media (max-width: 640px) {
    body { padding: 0.75rem; }
    .brand-lockup { flex-direction: column; gap: 0.6rem; }
    .brand-text { text-align: center; }
    .brand-word { font-size: 1.9rem; }
    .brand-tagline { letter-spacing: 0.28em; }
    .brand-logo { width: 56px; height: 56px; }
    .status-bar { gap: 1rem; flex-wrap: wrap; justify-content: center; }
    .engine-card { padding: 1rem; }
    .modal-box { width: 100% !important; max-width: 100% !important; max-height: 88vh; }
    .em-grid { grid-template-columns: 1fr !important; }
    .modal-body div[style*="display:flex"] { flex-wrap: wrap; }
    .toast { left: 1rem; right: 1rem; bottom: 1rem; }
    .onboard { flex-wrap: wrap; }
    .hf-file-row { flex-wrap: wrap; }
  }
  /* ── UI pass 2: compact cards, toolbar, split view, drag-reorder ── */
  .header { margin-bottom: 1rem; padding-bottom: 1rem; }
  .toolbar { display:flex; justify-content:space-between; align-items:center; gap:0.75rem 1.5rem; flex-wrap:wrap; max-width:1600px; margin:0 auto 1.25rem; }
  .legend { display:flex; align-items:center; gap:1.25rem; font-size:0.8rem; color:var(--text-muted); }
  .legend span { display:flex; align-items:center; gap:0.4rem; }
  .legend .dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
  .legend .dot.green { background:var(--ice); box-shadow:0 0 6px var(--ice); }
  .legend .dot.red { background:var(--red); box-shadow:0 0 6px var(--red); }
  .legend .dot.yellow { background:var(--sky); box-shadow:0 0 6px var(--sky); }
  .tools { display:flex; align-items:center; gap:0.5rem; flex-wrap:wrap; }

  .split-view { display:flex; align-items:stretch; max-width:1600px; margin:0 auto; }
  .pane { min-width:0; }
  #enginesPane { flex:0 0 auto; }
  #harnessPane { flex:1 1 auto; }
  .pane-title { color:var(--ice); font-size:0.95rem; font-weight:600; letter-spacing:0.05em; text-transform:uppercase; margin-bottom:0.6rem; }
  .pane-head { display:flex; align-items:baseline; justify-content:space-between; gap:0.75rem; margin-bottom:0.6rem; }
  .pane-head .pane-title { margin-bottom:0; }
  .pane-note { color:var(--text-muted); font-size:0.78rem; text-align:right; }
  #enginesGrid, #harnessesGrid { align-items:start; }
  .engine-card, .harness-card { align-self:start; }
  .confirm-box { width:420px; }
  .confirm-text { color:var(--text-primary); font-size:0.9rem; line-height:1.5; }
  .confirm-note { color:var(--text-muted); font-size:0.8rem; margin-top:0.5rem; }
  .rm-choice { display:block; width:100%; text-align:left; margin-top:0.6rem; padding:0.6rem 0.9rem; }
  .rm-choice .rm-choice-title { font-weight:600; font-size:0.9rem; }
  .rm-choice .rm-choice-sub { font-size:0.75rem; opacity:0.85; margin-top:0.15rem; }
  .rm-choice:disabled { opacity:0.45; cursor:not-allowed; }
  .rm-paths { background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:0.5rem 0.7rem; margin-top:0.6rem; font-family:ui-monospace,monospace; font-size:0.72rem; color:var(--text-muted); max-height:180px; overflow-y:auto; word-break:break-all; }
  .rm-reason { color:var(--text-muted); font-size:0.78rem; margin-top:0.5rem; }
  .rm-warn { color:var(--btn-stop); font-size:0.8rem; margin-top:0.5rem; font-weight:600; }
  .splitter { flex:0 0 14px; cursor:col-resize; display:flex; align-items:center; justify-content:center; touch-action:none; }
  .splitter-grip { width:4px; height:64px; border-radius:2px; background:var(--border); transition:background 0.15s; }
  .splitter:hover .splitter-grip, .splitter.active .splitter-grip { background:var(--sky); }

  .engines-grid { grid-template-columns:repeat(auto-fill, minmax(230px, 1fr)); gap:0.75rem; position:relative; --lm-min-col:230px; }
  .engine-card { padding:0.85rem 0.95rem; border-radius:10px; display:flex; flex-direction:column; }
  .engine-header { margin-bottom:0.6rem; }
  .engine-name { font-size:1.02rem; gap:0.45rem; }
  .status-indicator { width:10px; height:10px; }
  .engine-status { font-size:0.78rem; }
  .engine-actions { gap:0.4rem; margin-bottom:0.7rem; }
  .engine-actions .btn { flex:1; justify-content:center; padding:0.38rem 0.5rem; font-size:0.78rem; }
  .btn { padding:0.42rem 0.8rem; font-size:0.82rem; }
  .models-section { padding-top:0.6rem; }
  .models-title { font-size:0.72rem; margin-bottom:0.4rem; }
  .models-list { max-height:170px; gap:0.35rem; }
  .model-item { padding:0.32rem 0.55rem; font-size:0.82rem; gap:0.45rem; }
  .model-size, .model-time { font-size:0.72rem; }

  .harness-card { display:flex; flex-direction:column; background:var(--bg-secondary); border:1px solid var(--border); border-radius:10px; padding:0.85rem 0.95rem; }
  .harness-head { display:flex; justify-content:space-between; align-items:center; gap:0.5rem; margin-bottom:0.4rem; }
  .harness-name { font-weight:600; color:var(--text-primary); font-size:1.02rem; }
  .harness-state { display:flex; align-items:center; gap:0.4rem; color:var(--text-muted); font-size:0.78rem; }
  .harness-state .dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
  .harness-state .dot.green { background:var(--ice); box-shadow:0 0 6px var(--ice); }
  .harness-state .dot.red { background:var(--red); box-shadow:0 0 6px var(--red); }
  .harness-detail { color:var(--text-muted); font-size:0.75rem; min-height:2.1em; margin-bottom:0.6rem; word-break:break-word; }
  .harness-actions { display:flex; gap:0.4rem; margin-top:auto; }
  .harness-actions .btn { flex:1; justify-content:center; padding:0.38rem 0.5rem; font-size:0.78rem; }

  .engine-card[draggable="true"], .harness-card[draggable="true"] { cursor:grab; }
  .engine-card.dragging, .harness-card.dragging { opacity:0.35; cursor:grabbing; }
  .engine-card.drag-over, .harness-card.drag-over { border-color:var(--ice); box-shadow:0 0 10px var(--sky-dim); }

  @media (max-width: 900px) {
    .split-view { flex-direction:column; }
    .splitter { display:none; }
    #enginesPane, #harnessPane { flex:1 1 auto; width:100%; }
    .engines-grid { grid-template-columns:repeat(auto-fill, minmax(200px, 1fr)); --lm-min-col:200px; }
    .toolbar { justify-content:center; }
  }
</style>
</head>
<body>

<div class="header">
  <div class="brand-lockup">
    <div class="brand-logo"><svg viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="LocalMotion rail train logo"><defs><linearGradient id="lmGrad" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#7dd3fc"/><stop offset="0.55" stop-color="#38bdf8"/><stop offset="1" stop-color="#2563eb"/></linearGradient></defs><rect x="2.5" y="2.5" width="59" height="59" rx="16" fill="#0d1526" stroke="url(#lmGrad)" stroke-width="2.5"/><g stroke="#7dd3fc" stroke-width="3" stroke-linecap="round" opacity="0.75"><line x1="9" y1="25" x2="17" y2="25"/><line x1="7" y1="32" x2="15" y2="32"/><line x1="9" y1="39" x2="17" y2="39"/></g><path d="M22 19 H37 C45 19 51.5 24.5 53.5 32.5 L54.6 37 C55.3 39.9 53.2 42.5 50.2 42.5 H22 C19.2 42.5 17 40.3 17 37.5 V24 C17 21.2 19.2 19 22 19 Z" fill="url(#lmGrad)"/><rect x="21.5" y="24.5" width="11" height="8" rx="2" fill="#0d1526"/><circle cx="48.5" cy="36.5" r="2.6" fill="#fbbf24"/><circle cx="26" cy="47.5" r="3.2" fill="#93a2bc"/><circle cx="45" cy="47.5" r="3.2" fill="#93a2bc"/><line x1="12" y1="54" x2="52" y2="54" stroke="#5d6d89" stroke-width="2.5" stroke-linecap="round"/></svg></div>
    <div class="brand-text">
      <div class="brand-word">Local<span class="motion">Motion</span></div>
      <div class="brand-tagline">Know You Can</div>
    </div>
  </div>
</div>

<div class="toolbar">
  <div class="legend">
    <span><span class="dot green"></span> Active</span>
    <span><span class="dot yellow"></span> Starting</span>
    <span><span class="dot red"></span> Inactive</span>
    <span><span class="error-badge">!!</span> Error</span>
  </div>
  <div class="tools">
    <button class="btn btn-start" onclick="openHFModal()">🔍 Browse HF</button>
    <button class="btn btn-restart" onclick="openEngineModal()">⚙ Add Engine</button>
    <button class="btn btn-restart" onclick="openAddHarnessModal()">⚙ Add Harness</button>
    <button class="btn btn-restart" onclick="openCatalogModal()">◉ Detection</button>
  </div>
</div>

<div class="onboard" id="onboardHint">
  <span class="onboard-icon">🚂</span>
  <div><strong>New here?</strong> Have your agent set LocalMotion up for you — point it at the agent skill:
  <code>~/Projects/infrastructure/engines/docs/agent-skill.md</code></div>
  <button class="onboard-dismiss" onclick="dismissOnboard()">Got it</button>
</div>

<div id="hfModal" class="modal-overlay" onclick="closeHFModal(event)">
  <div class="modal-box hf-modal-box" onclick="event.stopPropagation()">
    <div class="modal-header">
      <div>
        <div class="modal-title">HuggingFace Models</div>
        <div class="modal-subtitle" id="hfSubtitle">Search HuggingFace and stock the depot</div>
      </div>
      <button onclick="closeHFModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body">
      <div style="display:flex;gap:0.5rem;align-items:center;margin-bottom:0.75rem;">
        <span style="color:var(--text-muted);font-size:0.85rem;white-space:nowrap;">Download location:</span>
        <input id="hfDownloadRoot" class="hf-input" style="flex:1;" placeholder="/Volumes/models/llm">
        <button class="btn btn-restart" style="font-size:0.8rem;padding:0.35rem 0.75rem;" onclick="saveDownloadRoot()">Save</button>
      </div>
      <div style="display:flex;gap:0.5rem;margin-bottom:0.75rem;">
        <input id="hfQuery" class="hf-input" placeholder="Search models (e.g. qwen3, llama)" onkeydown="if(event.key==='Enter') searchHF()">
        <select id="hfLibrary" class="hf-input" style="flex:0 0 110px;">
          <option value="">All</option>
          <option value="gguf">GGUF</option>
          <option value="mlx">MLX</option>
        </select>
        <button class="btn btn-start" onclick="searchHF()">Search</button>
      </div>
      <div id="hfResults" class="hf-scroll"><p style="color:var(--text-muted);">Type a query and press Search.</p></div>
      <div id="hfDetails" style="display:none;"></div>
      <div class="hf-section-title">Downloaded Models</div>
      <div id="hfDownloaded"><p style="color:var(--text-muted);font-size:0.85rem;">Loading...</p></div>
    </div>
  </div>
</div>

<div id="engineModal" class="modal-overlay" onclick="closeEngineModal(event)">
  <div class="modal-box" onclick="event.stopPropagation()" style="width:600px;max-width:92%;">
    <div class="modal-header">
      <div>
        <div class="modal-title" id="engineModalTitle">Add Engine</div>
        <div class="modal-subtitle" id="engineModalSubtitle">Define an inference engine</div>
      </div>
      <button onclick="closeEngineModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body">
      <div class="em-grid" style="display:grid;grid-template-columns:1fr 1fr;gap:0.5rem 0.75rem;font-size:0.85rem;">
        <div><label style="color:var(--text-muted);">Engine key (lowercase)</label><input id="emName" class="hf-input" style="width:100%;" placeholder="e.g. vllm"></div>
        <div><label style="color:var(--text-muted);">Display name</label><input id="emDisplay" class="hf-input" style="width:100%;" placeholder="e.g. vLLM"></div>
        <div style="grid-column:1/-1;"><label style="color:var(--text-muted);">Start command (space-separated)</label><input id="emStart" class="hf-input" style="width:100%;" placeholder="e.g. ollama serve"></div>
        <div><label style="color:var(--text-muted);">Process name (for PID-based stop)</label><input id="emProcess" class="hf-input" style="width:100%;" placeholder="e.g. ollama"></div>
        <div><label style="color:var(--text-muted);">Status port (optional)</label><input id="emPort" class="hf-input" style="width:100%;" type="number" placeholder="e.g. 11434"></div>
        <div style="grid-column:1/-1;"><label style="color:var(--text-muted);">Model command (space-separated, optional)</label><input id="emModelCmd" class="hf-input" style="width:100%;" placeholder="e.g. ollama list"></div>
        <div><label style="color:var(--text-muted);">Model parse</label><select id="emParse" class="hf-input" style="width:100%;"><option value="text">text</option><option value="regex">regex</option></select></div>
        <div style="display:flex;align-items:end;"><label style="color:var(--text-muted);"><input type="checkbox" id="emPrefer"> Prefer running model</label></div>
        <div style="grid-column:1/-1;"><label style="color:var(--text-muted);">Env vars (KEY=VALUE per line, optional)</label><textarea id="emEnv" class="hf-input" style="width:100%;min-height:56px;font-family:monospace;font-size:0.8rem;"></textarea></div>
      </div>
    </div>
    <div class="modal-footer">
      <button id="emRemove" onclick="removeEngine()" class="btn btn-stop" style="margin-right:auto;display:none;">Remove Engine</button>
      <button onclick="closeEngineModal()" class="btn btn-restart">Cancel</button>
      <button onclick="saveEngine()" class="btn btn-start">Save</button>
    </div>
  </div>
</div>

<div id="harnessModal" class="modal-overlay" onclick="closeHarnessModal(event)">
  <div class="modal-box" onclick="event.stopPropagation()" style="width:560px;max-width:92%;">
    <div class="modal-header">
      <div>
        <div class="modal-title" id="harnessModalTitle">Harness Settings</div>
        <div class="modal-subtitle" id="harnessModalSubtitle"></div>
      </div>
      <button onclick="closeHarnessModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body">
      <div id="harnessForm" style="display:none;font-size:0.85rem;">
        <label style="color:var(--text-muted);">Harness key</label><input id="hmName" class="hf-input" style="width:100%;margin-bottom:0.5rem;" placeholder="e.g. my-agent">
        <label style="color:var(--text-muted);">Display name</label><input id="hmDisplay" class="hf-input" style="width:100%;margin-bottom:0.5rem;" placeholder="e.g. My Agent">
        <label style="color:var(--text-muted);">Config file path (absolute)</label><input id="hmPath" class="hf-input" style="width:100%;" placeholder="/Users/you/.myagent/config.json">
      </div>
      <textarea id="harnessSettingsContent" style="display:none;width:100%;min-height:280px;background:var(--bg-primary);color:var(--text-primary);border:1px solid var(--border);border-radius:6px;padding:0.75rem;font-family:monospace;font-size:0.85rem;resize:vertical;"></textarea>
      <p id="harnessSettingsNote" style="display:none;color:var(--text-muted);font-size:0.85rem;"></p>
    </div>
    <div class="modal-footer">
      <button onclick="closeHarnessModal()" class="btn btn-restart">Cancel</button>
      <button id="harnessSaveBtn" onclick="saveHarness()" class="btn btn-start">Save</button>
    </div>
  </div>
</div>

<div id="catalogModal" class="modal-overlay" onclick="closeCatalogModal(event)">
  <div class="modal-box" onclick="event.stopPropagation()" style="width:640px;max-width:94%;">
    <div class="modal-header">
      <div>
        <div class="modal-title">Detection &amp; Tracking</div>
        <div class="modal-subtitle">Check what LocalMotion tracks — uncheck to stop tracking, hide what you don't use. Untracking an engine never stops it.</div>
      </div>
      <button onclick="closeCatalogModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body" id="catalogBody" style="font-size:0.85rem;">Loading…</div>
    <div class="modal-footer">
      <button onclick="closeCatalogModal()" class="btn btn-restart">Done</button>
    </div>
  </div>
</div>

<div class="split-view" id="splitView">
  <div class="pane" id="enginesPane">
    <div class="pane-title">Engines</div>
    <div class="engines-grid" id="enginesGrid"></div>
  </div>
  <div class="splitter" id="splitter" title="Drag to resize"><span class="splitter-grip"></span></div>
  <div class="pane" id="harnessPane">
    <div class="pane-head">
      <div class="pane-title">Harnesses</div>
      <p class="pane-note">The caboose crew — start, stop and restart harness services.</p>
    </div>
    <div class="engines-grid" id="harnessesGrid"></div>
  </div>
</div>

<div id="confirmModal" class="modal-overlay" onclick="closeConfirmModal(event)">
  <div class="modal-box confirm-box" onclick="event.stopPropagation()">
    <div class="modal-header">
      <div class="modal-title" id="confirmTitle">Remove</div>
      <button onclick="closeConfirmModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body">
      <div class="confirm-text" id="confirmText"></div>
      <div class="confirm-note" id="confirmNote"></div>
    </div>
    <div class="modal-footer">
      <button onclick="closeConfirmModal()" class="btn btn-restart">Cancel</button>
      <button id="confirmOkBtn" class="btn btn-stop">Remove</button>
    </div>
  </div>
</div>

<div id="removeModal" class="modal-overlay" onclick="closeRemoveModal(event)">
  <div class="modal-box confirm-box" onclick="event.stopPropagation()">
    <div class="modal-header">
      <div class="modal-title" id="removeModalTitle">Remove</div>
      <button onclick="closeRemoveModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
    </div>
    <div class="modal-body">
      <div class="confirm-text" id="removeModalText"></div>
      <div id="removeModalPaths"></div>
      <div id="removeModalReason"></div>
      <div class="rm-warn" id="removeModalWarn" style="display:none;"></div>
      <button id="rmFromLM" class="btn btn-restart rm-choice">
        <div class="rm-choice-title">From LocalMotion</div>
        <div class="rm-choice-sub">Remove the entry from LocalMotion only. Installed software is NOT touched.</div>
      </button>
      <div class="rm-reason" id="rmFromNote" style="display:none;"></div>
      <button id="rmComplete" class="btn btn-stop rm-choice">
        <div class="rm-choice-title">Completely</div>
        <div class="rm-choice-sub">Stop the service and delete the files LocalMotion owns (macOS only). Every deletion is logged.</div>
      </button>
      <div class="rm-reason" id="rmCompleteReason" style="display:none;"></div>
      <div id="rmPathBox" style="display:none; margin-top:0.7rem;">
        <div style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.35rem;">Install location (macOS only):</div>
        <div style="display:flex; gap:0.4rem;">
          <input id="rmPathInput" type="text" autocomplete="off" style="flex:1; padding:0.45rem 0.6rem; border-radius:6px; border:1px solid var(--border); background:var(--bg-main); color:var(--text-primary); font-size:0.85rem;" />
          <button id="rmPathBrowse" class="btn btn-restart" style="padding:0.3rem 0.7rem; font-size:0.75rem;">Browse</button>
        </div>
        <div id="rmBrowsePanel" style="display:none; margin-top:0.4rem; max-height:150px; overflow:auto; border:1px solid var(--border); border-radius:6px;"></div>
      </div>
      <div id="rmConfirmBox" style="display:none; margin-top:0.7rem;">
        <div style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.35rem;">Type the name <b id="rmConfirmName"></b> to confirm complete removal:</div>
        <input id="rmConfirmInput" type="text" autocomplete="off" style="width:100%; padding:0.45rem 0.6rem; border-radius:6px; border:1px solid var(--border); background:var(--bg-main); color:var(--text-primary); font-size:0.85rem;" />
        <button id="rmConfirmGo" class="btn btn-stop rm-choice" style="margin-top:0.5rem;" disabled>
          <div class="rm-choice-title">Delete completely</div>
        </button>
      </div>
    </div>
    <div class="modal-footer">
      <button onclick="closeRemoveModal()" class="btn btn-restart">Cancel</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<div id="modelModal" class="modal-overlay" onclick="closeModelModal(event)">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-header">
            <div>
                <div class="modal-title" id="modalModelName">Model</div>
                <div class="modal-subtitle" id="modalEngineName">Engine</div>
            </div>
            <button onclick="closeModelModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
        </div>
        <div class="modal-body" id="modalBody">
            Loading framework integration...
        </div>
    </div>
</div>

<script>
const REFRESH_INTERVAL = 2000;
let engines = {};
let actionInProgress = {};
let lastHarnessData = {};
let cardDragging = false;

async function fetchHarnesses() {
  try {
    const res = await fetch('/api/harnesses');
    const data = await res.json();
    lastHarnessData = data;
    renderHarnesses(data);
  } catch (e) {
    console.error('harnesses fetch failed', e);
  }
}

function renderHarnesses(data) {
  const grid = document.getElementById('harnessesGrid');
  if (!grid) return;
  if (cardDragging) return; // don't rebuild the DOM mid-drag
  const names = orderNames(Object.keys(data || {}), 'lm-harness-order');
  if (!names.length) { grid.innerHTML = '<p style="color:var(--text-muted);">No harnesses on the rails yet — none detected.</p>'; return; }
  let html = '';
  for (const name of names) {
    const st = data[name] || {};
    const running = !!st.running;
    const isCustom = !!st.custom;
    const busy = !!actionInProgress['harness:' + name];
    const stateHtml = isCustom
      ? '<span class="harness-state"><span class="dot" style="background:var(--text-muted);"></span> config</span>'
      : `<span class="harness-state"><span class="dot ${running ? 'green' : 'red'}"></span> ${running ? 'running' : 'stopped'}</span>`;
    const actionsHtml = isCustom ? '' : `
        <div class="harness-actions">
          <button class="btn btn-start" ${busy ? 'disabled' : ''} onclick="harnessAction('${name}','start')">Start</button>
          <button class="btn btn-stop" ${busy ? 'disabled' : ''} onclick="harnessAction('${name}','stop')">Stop</button>
          <button class="btn btn-restart" ${busy ? 'disabled' : ''} onclick="harnessAction('${name}','restart')">Restart</button>
        </div>`;
    html += `
      <div class="harness-card" draggable="true" data-card="${name}">
        <div class="harness-head">
          <span class="harness-name">${st.display_name || name}</span>
          <span style="display:flex;align-items:center;gap:0.5rem;">
            ${stateHtml}
            <button class="btn btn-restart" onclick="openHarnessRemove('${name}')" title="Remove this harness from LocalMotion" style="padding:0.15rem 0.45rem;font-size:0.7rem;">✕</button>
          </span>
        </div>
        <div class="harness-detail">${st.detail || ''}</div>${actionsHtml}
      </div>`;
  }
  grid.innerHTML = html;
  attachDragReorder(grid);
  layoutMasonry(grid);
}

async function harnessAction(name, action) {
  const key = 'harness:' + name;
  if (actionInProgress[key]) return;
  actionInProgress[key] = true;
  showToast(`${name}: ${action}…`, 'info');
  try {
    const res = await fetch(`/api/harnesses/${encodeURIComponent(name)}/${action}`, { method: 'POST' });
    const data = await res.json();
    if (data.success) showToast(data.message || `${name} ${action} ok`, 'success');
    else showToast(data.message || data.error || `${name} ${action} failed`, 'error');
  } catch (e) {
    showToast(`${name} ${action} failed: ${e.message}`, 'error');
  } finally {
    actionInProgress[key] = false;
    fetchHarnesses();
  }
}

async function fetchEngines() {
  try {
    const res = await fetch('/api/engines');
    engines = await res.json();
    renderEngines();
  } catch (e) {
    showToast('Failed to fetch engine status', 'error');
  }
  fetchHarnesses();
}

function renderEngines() {
  const grid = document.getElementById('enginesGrid');
  if (cardDragging) return; // don't rebuild the DOM mid-drag

  // Save scroll positions before re-rendering
  const scrollPositions = {};
  const existingCards = grid.querySelectorAll('.engine-card');
  existingCards.forEach(card => {
    const name = card.id.replace('card-', '');
    const list = card.querySelector('.models-list');
    if (list) {
      scrollPositions[name] = list.scrollTop;
    }
  });
  
  grid.innerHTML = '';
  const orderedNames = orderNames(Object.keys(engines), 'lm-engine-order');
  const orderedEntries = orderedNames.filter(n => engines[n]).map(n => [n, engines[n]]);
  for (const [name, data] of orderedEntries) {
    const card = document.createElement('div');
    const statusClass = data.status || 'unknown';
    const isErr = statusClass === 'error';
    const isInProgress = actionInProgress[name];
    card.className = 'engine-card' + (statusClass === 'active' || statusClass === 'starting' ? ' active-card' : '') + (isErr ? ' error-card' : '');
    card.id = `card-${name}`;
    card.draggable = true;
    card.dataset.card = name;

    card.innerHTML = `
      <div class="engine-header">
        <div class="engine-name">
          <span class="status-indicator ${statusClass}"></span>
          ${isErr ? '<span class="error-badge">!!</span>' : ''}
          ${data.display_name || name}
        </div>
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <div class="engine-status">${statusClass}</div>
          <button class="btn btn-restart" onclick="openEngineModal('${name}')" title="Engine settings" style="padding:0.15rem 0.45rem;font-size:0.7rem;">⚙</button>
          <button class="btn btn-restart" onclick="openEngineRemove('${name}')" title="Remove this engine from LocalMotion" style="padding:0.15rem 0.45rem;font-size:0.7rem;">✕</button>
        </div>
      </div>
      ${isErr ? `<div class="engine-error-banner"><span>⚠</span><span>${rmEscape(data.error || 'This entry could not be resolved.')}</span></div>` : ''}
      <div class="engine-actions">
        <button class="btn btn-start" onclick="engineAction('${name}', 'start')" ${statusClass === 'active' || statusClass === 'starting' || isErr || isInProgress ? 'disabled' : ''}>
          ▶ Start
        </button>
        <button class="btn btn-stop" onclick="engineAction('${name}', 'stop')" ${statusClass === 'inactive' || isInProgress ? 'disabled' : ''}>
          ■ Stop
        </button>
        <button class="btn btn-restart" onclick="engineAction('${name}', 'restart')" ${statusClass === 'inactive' || isErr || isInProgress ? 'disabled' : ''}>
          ↻ Restart
        </button>
      </div>
      <div class="models-section">
        <div class="models-title">Models</div>
        <div class="models-list">
          ${data.models && data.models.length > 0
            ? data.models.map(m => `
                <div class="model-item" onclick="openModelModal('${name}','${m.name}')" style="cursor:pointer;">
                  <span class="model-dot ${m.status === 'loaded' ? 'loaded' : m.status === 'available' ? 'available' : 'error'}"></span>
                  <span class="model-name">${m.name}</span>
                  ${m.size ? `<span class="model-size">${m.size}</span>` : ''}
                  ${m.last_active ? `<span class="model-time">${m.last_active}</span>` : ''}
                </div>
              `).join('')
            : '<div class="no-models">No models aboard yet</div>'
          }
        </div>
      </div>
    `;

    grid.appendChild(card);
  }
  
  // Restore scroll positions
  const newCards = grid.querySelectorAll('.engine-card');
  newCards.forEach(card => {
    const name = card.id.replace('card-', '');
    if (scrollPositions[name] !== undefined) {
      const list = card.querySelector('.models-list');
      if (list) {
        list.scrollTop = scrollPositions[name];
      }
    }
  });
  attachDragReorder(grid);
  layoutMasonry(grid);
}

async function engineAction(name, action) {
  if (actionInProgress[name]) return;
  actionInProgress[name] = true;

  try {
    const res = await fetch(`/api/engines/${name}/${action}`, { method: 'POST' });
    const result = await res.json();

    if (result.error) {
      showToast(result.error, 'error');
    } else {
      showToast(`${name} ${action} initiated`, 'success');
    }
  } catch (e) {
    showToast(`Failed to ${action} ${name}`, 'error');
  } finally {
    delete actionInProgress[name];
    setTimeout(fetchEngines, 1500);
  }
}

function showToast(message, type) {
  const toast = document.getElementById('toast');
  toast.textContent = message;
  toast.className = `toast ${type} show`;
  setTimeout(() => { toast.className = 'toast'; }, 3000);
}

// ── card order persistence (localStorage; no backend changes) ──
function orderNames(names, key) {
  let order = [];
  try { order = JSON.parse(localStorage.getItem(key) || '[]'); } catch (e) { order = []; }
  if (!Array.isArray(order)) order = [];
  const known = order.filter(n => names.includes(n));
  const extra = names.filter(n => !order.includes(n));
  return known.concat(extra);
}

function saveOrder(names, key) {
  try { localStorage.setItem(key, JSON.stringify(names)); } catch (e) { /* private mode */ }
}

// ── masonry packing ──
// Cards keep their natural content height (model lists scroll internally,
// capped) and pack into the shortest column, so a short card never leaves
// dead space above the cards below it. Re-runs after every render and
// whenever a pane's width changes (window resize, splitter drag).
function layoutMasonry(grid) {
  const cards = Array.from(grid.querySelectorAll('[data-card]'));
  if (!cards.length) { grid.style.height = ''; return; }
  const cs = getComputedStyle(grid);
  const gapY = parseFloat(cs.rowGap) || 12;
  const gapX = parseFloat(cs.columnGap) || gapY;
  const minCol = parseFloat(cs.getPropertyValue('--lm-min-col')) || 230;
  const W = grid.clientWidth;
  if (W <= 0) return;
  const cols = Math.max(1, Math.floor((W + gapX) / (minCol + gapX)));
  const colW = (W - (cols - 1) * gapX) / cols;
  grid.style.position = 'relative';
  for (const c of cards) {
    c.style.position = 'absolute';
    c.style.top = '0';
    c.style.left = '0';
    c.style.width = colW + 'px';
  }
  const colH = new Array(cols).fill(0);
  for (const card of cards) {
    let ci = 0;
    for (let i = 1; i < cols; i++) if (colH[i] < colH[ci] - 0.5) ci = i;
    card.style.transform = 'translate(' + Math.round(ci * (colW + gapX)) + 'px,' + Math.round(colH[ci]) + 'px)';
    colH[ci] += card.offsetHeight + gapY;
  }
  grid.style.height = Math.max.apply(null, colH) - gapY + 'px';
}

// Re-pack when a pane's width changes. Height-only changes (set by
// layoutMasonry itself) are ignored, so this can't loop.
if (typeof ResizeObserver !== 'undefined') {
  const lmRO = new ResizeObserver(entries => {
    for (const e of entries) {
      const g = e.target;
      const w = Math.round(e.contentRect.width);
      if (g._lmW !== w) { g._lmW = w; layoutMasonry(g); }
    }
  });
  ['enginesGrid', 'harnessesGrid'].forEach(id => {
    const g = document.getElementById(id);
    if (g) lmRO.observe(g);
  });
}

// ── drag-to-reorder within a grid ──
function attachDragReorder(grid) {
  const key = grid.id === 'harnessesGrid' ? 'lm-harness-order' : 'lm-engine-order';
  if (!grid.dataset.dragReady) {
    grid.dataset.dragReady = '1';
    grid.addEventListener('dragover', ev => ev.preventDefault());
  }
  grid.querySelectorAll('[data-card]').forEach(card => {
    card.addEventListener('dragstart', ev => {
      cardDragging = true;
      card.classList.add('dragging');
      ev.dataTransfer.effectAllowed = 'move';
      try { ev.dataTransfer.setData('text/plain', card.dataset.card); } catch (e) { /* older browsers */ }
    });
    card.addEventListener('dragend', () => {
      cardDragging = false;
      card.classList.remove('dragging');
      grid.querySelectorAll('.drag-over').forEach(c => c.classList.remove('drag-over'));
    });
    card.addEventListener('dragover', ev => {
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move';
      if (card.classList.contains('dragging')) return;
      grid.querySelectorAll('.drag-over').forEach(c => c.classList.remove('drag-over'));
      card.classList.add('drag-over');
    });
    card.addEventListener('drop', ev => {
      ev.preventDefault();
      let srcName = '';
      try { srcName = ev.dataTransfer.getData('text/plain'); } catch (e) { /* older browsers */ }
      const targetName = card.dataset.card;
      if (!srcName || srcName === targetName) return;
      cardDragging = false; // let the re-render below run before dragend cleans up
      const names = Array.from(grid.querySelectorAll('[data-card]')).map(c => c.dataset.card);
      const order = orderNames(names, key);
      const from = order.indexOf(srcName);
      const to = order.indexOf(targetName);
      if (from < 0 || to < 0) return;
      order.splice(to, 0, order.splice(from, 1)[0]);
      saveOrder(order, key);
      if (grid.id === 'harnessesGrid') renderHarnesses(lastHarnessData);
      else renderEngines();
    });
  });
}

// ── draggable split between engines (left) and harnesses (right) ──
(function () {
  const splitView = document.getElementById('splitView');
  const splitter = document.getElementById('splitter');
  const enginesPane = document.getElementById('enginesPane');
  if (!splitView || !splitter || !enginesPane) return;
  let ratio = 0.6;
  try {
    const s = parseFloat(localStorage.getItem('lm-split-ratio'));
    if (s >= 0.25 && s <= 0.85) ratio = s;
  } catch (e) { /* private mode */ }
  function apply() {
    if (window.innerWidth <= 900) { enginesPane.style.flex = ''; return; }
    enginesPane.style.flex = '0 0 calc(' + (ratio * 100).toFixed(2) + '% - 7px)';
  }
  apply();
  window.addEventListener('resize', apply);
  splitter.addEventListener('pointerdown', ev => {
    if (window.innerWidth <= 900) return;
    ev.preventDefault();
    splitter.classList.add('active');
    try { splitter.setPointerCapture(ev.pointerId); } catch (e) { /* older browsers */ }
    const rect = splitView.getBoundingClientRect();
    const move = e => {
      ratio = Math.min(0.85, Math.max(0.25, (e.clientX - rect.left) / rect.width));
      apply();
    };
    const up = () => {
      splitter.classList.remove('active');
      splitter.removeEventListener('pointermove', move);
      splitter.removeEventListener('pointerup', up);
      try { localStorage.setItem('lm-split-ratio', String(ratio)); } catch (e) { /* private mode */ }
    };
    splitter.addEventListener('pointermove', move);
    splitter.addEventListener('pointerup', up);
  });
})();

fetchEngines();
setInterval(fetchEngines, REFRESH_INTERVAL);

let currentModalEngine = null;
let currentModalModel = null;

function openModelModal(engine, model) {
    currentModalEngine = engine;
    currentModalModel = model;
    document.getElementById('modalModelName').textContent = model;
    document.getElementById('modalEngineName').textContent = engine;
    document.getElementById('modalBody').innerHTML = '<div style="text-align:center;padding:2rem;"><span class="dot yellow"></span> Loading frameworks...</div>';
    document.getElementById('modelModal').classList.add('show');
    loadModelFrameworks(engine, model);
}

function closeModelModal(event) {
    if (event && event.target !== event.currentTarget) return;
    document.getElementById('modelModal').classList.remove('show');
}

async function loadModelFrameworks(engine, model) {
    try {
        const res = await fetch('/api/frameworks');
        const frameworks = await res.json();
        
        if (!frameworks || typeof frameworks !== 'object' || Object.keys(frameworks).length === 0) {
            document.getElementById('modalBody').innerHTML = '<p>No frameworks detected.</p>';
            return;
        }
        
        let html = '<div style="margin-bottom:1rem;"><h3 style="color:var(--ice);margin-bottom:0.5rem;">Model File</h3><p style="color:var(--text-muted);font-size:0.85rem;">View or edit inference parameters (temperature, top_k, etc.).</p>';
        html += `<button class="btn btn-restart" onclick="openModelFileModal('${engine.replace(/'/g, "\\'")}','${model.replace(/'/g, "\\'")}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;">View/Edit Model File</button>`;
        html += '</div>';

        html += '<div style="margin-bottom:1rem;"><h3 style="color:var(--ice);margin-bottom:0.5rem;">Available Frameworks</h3><p style="color:var(--text-muted);font-size:0.85rem;">Add or remove this model from framework registries.</p></div>';
        
        for (const [fwName, fwInfo] of Object.entries(frameworks)) {
            html += `
                <div class="framework-item" style="background:var(--bg-secondary);border:1px solid var(--border);border-radius:8px;padding:1rem;margin-bottom:0.75rem;">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.5rem;">
                        <div>
                            <span style="font-weight:600;color:var(--text-primary);">${fwInfo.display_name}</span>
                            <span style="color:var(--text-muted);font-size:0.8rem;margin-left:0.5rem;">${fwInfo.config_path}</span>
                        </div>
                        <span class="fw-status" id="fw-status-${fwName}" style="color:var(--text-muted);font-size:0.8rem;">checking...</span>
                    </div>
                    <div style="display:flex;gap:0.5rem;">
                        <button class="btn btn-start" onclick="addModelToFramework('${fwName}','${model.replace(/'/g, "\\'")}','${engine}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;">Add</button>
                        <button class="btn btn-stop" onclick="removeModelFromFramework('${fwName}','${model.replace(/'/g, "\\'")}','${engine}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;">Remove</button>
                        <button class="btn btn-restart" onclick="viewFrameworkConfig('${fwName}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;">View Config</button>
                        <button class="btn btn-restart" onclick="openHarnessSettings('${fwName}','${model.replace(/'/g, "\\'")}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;">Edit Settings</button>
                        ${fwInfo.custom ? `<button class="btn btn-stop" onclick="removeCustomHarness('${fwName}')" style="font-size:0.8rem;padding:0.35rem 0.75rem;" title="Remove this harness registration">✕ Harness</button>` : ''}
                    </div>
                </div>`;
        }
        
        html += `<div style="margin-top:0.5rem;"><button class="btn btn-start" onclick="openAddHarnessModal()" style="font-size:0.8rem;padding:0.35rem 0.75rem;">+ Add Harness</button></div>`;
        document.getElementById('modalBody').innerHTML = html;
        
        // Check which frameworks have this model
        for (const fwName of Object.keys(frameworks)) {
            checkFrameworkHasModel(fwName, model);
        }
        
    } catch (e) {
        document.getElementById('modalBody').innerHTML = `<p style="color:var(--red);">Error loading frameworks: ${e.message}</p>`;
    }
}

async function checkFrameworkHasModel(fwName, model) {
    try {
        const res = await fetch(`/api/frameworks/${fwName}`);
        const data = await res.json();
        const statusEl = document.getElementById(`fw-status-${fwName}`);
        if (statusEl) {
            if (data.models && data.models.includes(model)) {
                statusEl.textContent = '✓ Registered';
                statusEl.style.color = 'var(--green)';
            } else {
                statusEl.textContent = 'Not registered';
                statusEl.style.color = 'var(--text-muted)';
            }
        }
    } catch (e) {
        const statusEl = document.getElementById(`fw-status-${fwName}`);
        if (statusEl) {
            statusEl.textContent = 'Error';
            statusEl.style.color = 'var(--red)';
        }
    }
}

async function addModelToFramework(fwName, model, engine) {
    if (fwName === 'ollama') {
        // No registry pulls: register via `ollama create` from a local Modelfile
        const existing = prompt("Create model in Ollama from a Modelfile.\nPath to Modelfile (default: ~/.engine-manager/modelfiles/" + engine + "/" + model + ".Modelfile):", "~/.engine-manager/modelfiles/" + engine + "/" + model + ".Modelfile");
        if (existing === null) return;
        const pathArg = existing.trim() || ("~/.engine-manager/modelfiles/" + engine + "/" + model + ".Modelfile");
        try {
            const res = await fetch(`/api/frameworks/${fwName}/models/${model}`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({path: pathArg, engine: engine})
            });
            const result = await res.json();
            showToast(result.message || `Added to ${fwName}`, result.success ? 'success' : 'error');
            checkFrameworkHasModel(fwName, model);
        } catch (e) {
            showToast(`Error: ${e.message}`, 'error');
        }
        return;
    }
    try {
        const res = await fetch(`/api/frameworks/${fwName}/models/${model}`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({path: '', engine: engine})
        });
        const result = await res.json();
        showToast(result.message || `Added to ${fwName}`, result.success ? 'success' : 'error');
        // Refresh status
        checkFrameworkHasModel(fwName, model);
    } catch (e) {
        showToast(`Error: ${e.message}`, 'error');
    }
}

async function removeModelFromFramework(fwName, model, engine) {
    if (!confirm(`Remove '${model}' from ${fwName}?`)) return;
    try {
        const res = await fetch(`/api/frameworks/${fwName}/models/${model}`, {method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({engine: engine || ''})});
        const result = await res.json();
        showToast(result.message || `Removed from ${fwName}`, result.success ? 'success' : 'error');
        checkFrameworkHasModel(fwName, model);
    } catch (e) {
        showToast(`Error: ${e.message}`, 'error');
    }
}

function viewFrameworkConfig(fwName) {
    window.open(`http://localhost:8999/api/frameworks/${fwName}`);
}

async function openModelFileModal(engine, model) {
    // Close the main modal and open the modelfile editor
    closeModelModal();
    
    // Create modelfile editor modal if it doesn't exist
    let modal = document.getElementById('modelFileModal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'modelFileModal';
        modal.className = 'modal-overlay';
        modal.onclick = function(e) { closeModelFileModal(e); };
        modal.innerHTML = `
            <div class="modal-box" style="width:700px;max-width:90%;" onclick="event.stopPropagation()">
                <div class="modal-header">
                    <div>
                        <div class="modal-title" id="modelFileTitle">Model File</div>
                        <div class="modal-subtitle" id="modelFileSubtitle"></div>
                    </div>
                    <button onclick="closeModelFileModal()" class="btn btn-restart" style="padding: 0.25rem 0.5rem; font-size: 0.75rem;">✕</button>
                </div>
                <div class="modal-body">
                    <div style="margin-bottom:0.75rem;"><p style="color:var(--text-muted);font-size:0.85rem;">Edit inference parameters (temperature, top_k, top_p, etc.).</p></div>
                    <textarea id="modelFileContent" style="width:100%;min-height:300px;background:var(--bg-primary);color:var(--text-primary);border:1px solid var(--border);border-radius:6px;padding:0.75rem;font-family:monospace;font-size:0.85rem;resize:vertical;"></textarea>
                </div>
                <div class="modal-footer">
                    <button onclick="deleteModelFile()" class="btn btn-stop" style="margin-right:auto;">Delete</button>
                    <button onclick="closeModelFileModal()" class="btn btn-restart">Cancel</button>
                    <button onclick="saveModelFile()" class="btn btn-start">Save</button>
                </div>
            </div>`;
        document.body.appendChild(modal);
    }
    
    document.getElementById('modelFileSubtitle').textContent = `${engine} / ${model}`;
    document.getElementById('modelFileContent').value = 'Loading...';
    modal.classList.add('show');
    
    // Fetch current modelfile content
    try {
        const res = await fetch(`/api/engines/${engine}/models/${model}/modelfile`);
        const data = await res.json();
        if (data.success) {
            document.getElementById('modelFileContent').value = data.content;
        } else {
            document.getElementById('modelFileContent').value = `# Modelfile for ${model}\n# Edit parameters below\nPARAMETER temperature 0.7\nPARAMETER top_k 40\nPARAMETER top_p 0.9`;
        }
    } catch (e) {
        document.getElementById('modelFileContent').value = `# Error loading modelfile: ${e.message}`;
    }
}

function closeModelFileModal(event) {
    if (event && event.target !== event.currentTarget) return;
    const modal = document.getElementById('modelFileModal');
    if (modal) modal.classList.remove('show');
}

async function deleteModelFile() {
    const subtitle = document.getElementById('modelFileSubtitle').textContent;
    const parts = subtitle.split(' / ');
    const engine = parts[0];
    const model = parts[1];
    if (!confirm(`Delete the Modelfile for "${model}" (${engine})? This cannot be undone.`)) return;
    try {
        const res = await fetch(`/api/engines/${engine}/models/${model}/modelfile`, { method: 'DELETE' });
        const result = await res.json();
        if (result.success) {
            showToast('Model file deleted', 'success');
            closeModelFileModal();
        } else {
            showToast(result.message || result.error || 'Failed to delete', 'error');
        }
    } catch (e) {
        showToast(`Error: ${e.message}`, 'error');
    }
}

async function saveModelFile() {
    // Parse engine and model from subtitle
    const subtitle = document.getElementById('modelFileSubtitle').textContent;
    const parts = subtitle.split(' / ');
    const engine = parts[0];
    const model = parts[1];
    const content = document.getElementById('modelFileContent').value;

    try {
        const res = await fetch(`/api/engines/${engine}/models/${model}/modelfile`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({content: content})
        });
        const result = await res.json();
        if (result.success) {
            showToast('Model file saved', 'success');
            closeModelFileModal();
        } else {
            showToast(result.message || 'Failed to save', 'error');
        }
    } catch (e) {
        showToast(`Error: ${e.message}`, 'error');
    }
}

// ── HuggingFace browse/download ──────────────────────────────
let hfActiveJob = null;
let hfPollTimer = null;

function openHFModal() {
  document.getElementById('hfModal').classList.add('show');
  loadDownloadRoot();
  loadDownloaded();
  if (document.getElementById('hfResults').children.length === 0) {
    browseHF();
  }
}

function closeHFModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('hfModal').classList.remove('show');
}

function fmtBytes(n) {
  if (!n && n !== 0) return '';
  const num = Number(n);
  if (num >= 1073741824) return (num / 1073741824).toFixed(1) + ' GB';
  if (num >= 1048576) return Math.round(num / 1048576) + ' MB';
  return Math.round(num / 1024) + ' KB';
}

function fmtCount(n) {
  if (!n && n !== 0) return '0';
  const num = Number(n);
  if (num >= 1000000) return (num / 1000000).toFixed(1) + 'M';
  if (num >= 1000) return (num / 1000).toFixed(1) + 'k';
  return String(num);
}

async function browseHF() {
  const lib = document.getElementById('hfLibrary').value || 'gguf';
  try {
    const res = await fetch('/api/hf/browse?library=' + encodeURIComponent(lib) + '&limit=30');
    const data = await res.json();
    renderHFResults(data.models || []);
  } catch (e) {
    showToast('Failed to browse HF models', 'error');
  }
}

async function searchHF() {
  const q = document.getElementById('hfQuery').value.trim();
  const lib = document.getElementById('hfLibrary').value;
  if (!q) { browseHF(); return; }
  document.getElementById('hfResults').innerHTML = '<p style="color:var(--text-muted);">Searching...</p>';
  document.getElementById('hfDetails').style.display = 'none';
  try {
    const res = await fetch('/api/hf/search?search=' + encodeURIComponent(q) + '&library=' + encodeURIComponent(lib) + '&limit=30');
    const data = await res.json();
    renderHFResults(data.models || []);
  } catch (e) {
    document.getElementById('hfResults').innerHTML = '<p style="color:var(--red,#f87171);">Search failed</p>';
  }
}

function renderHFResults(models) {
  const box = document.getElementById('hfResults');
  if (!models.length) {
    box.innerHTML = '<p style="color:var(--text-muted);">No results.</p>';
    return;
  }
  box.innerHTML = models.map(m => `
    <div class="hf-card" onclick="selectHFModel('${m.id.replace(/'/g, "\\'")}')">
      <div class="hf-card-name">${m.id}</div>
      <div class="hf-card-meta">
        ${m.library ? `<span>📦 ${m.library}</span>` : ''}
        <span>⬇ ${fmtCount(m.downloads)}</span>
        <span>❤️ ${fmtCount(m.likes)}</span>
        ${m.pipeline_tag ? `<span>${m.pipeline_tag}</span>` : ''}
      </div>
      <div class="hf-card-tags">${(m.tags || []).slice(0, 5).map(t => `<span class="hf-tag">${t}</span>`).join('')}</div>
    </div>
  `).join('');
}

async function selectHFModel(id) {
  document.getElementById('hfDetails').style.display = 'block';
  document.getElementById('hfDetails').innerHTML = '<p style="color:var(--text-muted);">Loading details...</p>';
  document.getElementById('hfSubtitle').textContent = id;
  try {
    const res = await fetch('/api/hf/model/' + encodeURIComponent(id));
    const d = await res.json();
    if (d.error) {
      document.getElementById('hfDetails').innerHTML = `<p style="color:var(--red,#f87171);">${d.error}</p>`;
      return;
    }
    renderHFDetails(d);
  } catch (e) {
    document.getElementById('hfDetails').innerHTML = '<p style="color:var(--red,#f87171);">Failed to load model details</p>';
  }
}

function renderHFDetails(d) {
  const files = (d.files || []).filter(f => f.size && f.size > 1024 * 1024);
  const arch = d.architecture || 'unknown';
  const ctx = d.context_length ? fmtBytes(d.context_length * 2) : '';
  let html = `
    <div style="background:var(--bg-secondary);border:1px solid var(--border);border-radius:8px;padding:0.75rem 1rem;margin-bottom:0.75rem;">
      <div style="font-weight:600;color:var(--ice);">${d.id}</div>
      <div style="color:var(--text-muted);font-size:0.8rem;margin-top:0.25rem;">
        ${arch} · ${d.library || 'unknown library'} · ctx ${d.context_length ? d.context_length.toLocaleString() : '?'} · ⬇ ${fmtCount(d.downloads)} · ❤️ ${fmtCount(d.likes)}
      </div>
      <div class="hf-card-tags" style="margin-top:0.4rem;">${(d.tags || []).slice(0, 8).map(t => `<span class="hf-tag">${t}</span>`).join('')}</div>
    </div>
    <div class="hf-section-title">Files (${files.length})</div>
    <div class="hf-scroll">
      ${files.slice(0, 40).map(f => `
        <div class="hf-file-row">
          <span class="hf-file-name">${f.rfilename}</span>
          <span style="display:flex;align-items:center;gap:0.5rem;">
            <span style="color:var(--text-muted);font-size:0.8rem;white-space:nowrap;">${fmtBytes(f.size)}</span>
            <button class="btn btn-start" style="font-size:0.75rem;padding:0.2rem 0.6rem;" onclick="downloadHFModel('${d.id.replace(/'/g, "\\'")}','${f.rfilename.replace(/'/g, "\\'")}')">Download</button>
          </span>
        </div>
      `).join('')}
      ${files.length > 40 ? `<p style="color:var(--text-muted);font-size:0.8rem;">…and ${files.length - 40} more</p>` : ''}
    </div>
    <div id="hfDownloadProgress" style="display:none;"></div>
  `;
  document.getElementById('hfDetails').innerHTML = html;
}

async function downloadHFModel(modelId, filename) {
  const progressBox = document.getElementById('hfDownloadProgress');
  if (progressBox) {
    progressBox.style.display = 'block';
    progressBox.innerHTML = `
      <div class="hf-progress-wrap">
        <div class="hf-progress-bar"><div class="hf-progress-fill" id="hfProgressFill"></div></div>
        <div class="hf-progress-text" id="hfProgressText">Starting download...</div>
      </div>
    `;
  }
  try {
    const res = await fetch('/api/hf/download', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model_id: modelId, filename: filename, framework: 'ollama', overrides: {}})
    });
    const data = await res.json();
    if (data.error) {
      if (progressBox) progressBox.innerHTML = `<p style="color:var(--red,#f87171);">${data.error}</p>`;
      return;
    }
    hfActiveJob = data.job_id;
    pollHFJob();
  } catch (e) {
    if (progressBox) progressBox.innerHTML = `<p style="color:var(--red,#f87171);">Error: ${e.message}</p>`;
  }
}

async function pollHFJob() {
  if (!hfActiveJob) return;
  try {
    const res = await fetch('/api/hf/download/status/' + hfActiveJob);
    const job = await res.json();
    const fill = document.getElementById('hfProgressFill');
    const text = document.getElementById('hfProgressText');
    if (fill && text) {
      const pct = job.progress_pct || 0;
      fill.style.width = pct + '%';
      text.textContent = `${job.message || job.status}${job.bytes_total ? ' — ' + fmtBytes(job.bytes_done) + ' / ' + fmtBytes(job.bytes_total) : ''}`;
    }
    if (job.status === 'done') {
      if (hfPollTimer) { clearInterval(hfPollTimer); hfPollTimer = null; }
      const reg = job.result && job.result.registration ? job.result.registration : null;
      const regMsg = reg ? (reg.success ? 'registered' : 'registration failed: ' + (reg.message || '')) : '';
      showToast('Download complete — ' + (job.result ? job.result.model_name : '') + ' (' + regMsg + ')', reg && !reg.success ? 'error' : 'success');
      hfActiveJob = null;
      loadDownloaded();
      return;
    }
    if (job.status === 'error') {
      if (hfPollTimer) { clearInterval(hfPollTimer); hfPollTimer = null; }
      showToast('Download failed: ' + (job.message || 'error'), 'error');
      hfActiveJob = null;
      return;
    }
  } catch (e) { /* keep polling */ }
  hfPollTimer = setTimeout(pollHFJob, 2000);
}

async function loadDownloaded() {
  const box = document.getElementById('hfDownloaded');
  if (!box) return;
  try {
    const res = await fetch('/api/hf/downloaded');
    const data = await res.json();
    const models = data.models || [];
    if (!models.length) {
      box.innerHTML = '<p style="color:var(--text-muted);font-size:0.85rem;">No downloaded models yet.</p>';
      return;
    }
    box.innerHTML = models.map(m => `
      <div class="hf-downloaded-item">
        <div>
          <div style="font-weight:600;color:var(--text-primary);font-size:0.85rem;">${m.name}</div>
          <div style="color:var(--text-muted);font-size:0.75rem;">${m.model_id || ''} · ${m.framework || ''}</div>
        </div>
        <button class="btn btn-stop" style="font-size:0.75rem;padding:0.2rem 0.6rem;" onclick="deleteHFModel('${m.name.replace(/'/g, "\\'")}')">Delete</button>
      </div>
    `).join('');
  } catch (e) {
    box.innerHTML = '<p style="color:var(--text-muted);font-size:0.85rem;">Failed to load downloaded list.</p>';
  }
}

async function deleteHFModel(name) {
  if (!confirm(`Delete '${name}'? This removes the files and framework registrations. This cannot be undone.`)) return;
  try {
    const res = await fetch('/api/hf/delete', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model_name: name})
    });
    const data = await res.json();
    if (data.success) {
      showToast('Deleted ' + name + ' (' + fmtBytes(data.bytes_freed || 0) + ' freed)', 'success');
      loadDownloaded();
    } else {
      showToast(data.error || 'Delete failed', 'error');
    }
  } catch (e) {
    showToast('Error: ' + e.message, 'error');
  }
}

// ── download location (item 1) ──────────────────────────────
async function loadDownloadRoot() {
  try {
    const res = await fetch('/api/settings');
    const d = await res.json();
    const el = document.getElementById('hfDownloadRoot');
    if (el && d.hf_download_root) el.value = d.hf_download_root;
  } catch (e) { /* non-fatal */ }
}

async function saveDownloadRoot() {
  const el = document.getElementById('hfDownloadRoot');
  try {
    const res = await fetch('/api/settings', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({hf_download_root: el.value.trim()})
    });
    const d = await res.json();
    if (d.success) {
      el.value = d.hf_download_root;
      showToast('Download location saved: ' + d.hf_download_root, 'success');
    } else {
      showToast(d.error || 'Failed to save download location', 'error');
    }
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

// ── engine add / edit / remove (items 5, 7) ─────────────────
let engineModalEditing = null;

async function openEngineModal(name) {
  engineModalEditing = name || null;
  const modal = document.getElementById('engineModal');
  document.getElementById('engineModalTitle').textContent = name ? `Engine Settings — ${name}` : 'Add Engine';
  document.getElementById('engineModalSubtitle').textContent = name ? 'Edit this engine; changes apply immediately' : 'Define a new inference engine';
  document.getElementById('emRemove').style.display = name ? '' : 'none';
  document.getElementById('emName').disabled = !!name;
  // defaults
  let cfg = {};
  try {
    const res = await fetch('/api/engines-config');
    const d = await res.json();
    cfg = (d.engines || {})[name] || {};
  } catch (e) { /* defaults stay */ }
  document.getElementById('emName').value = name || '';
  document.getElementById('emDisplay').value = cfg.display_name || '';
  document.getElementById('emStart').value = Array.isArray(cfg.start_command) ? cfg.start_command.join(' ') : '';
  document.getElementById('emProcess').value = cfg.process_name || '';
  document.getElementById('emPort').value = cfg.status_port || '';
  document.getElementById('emModelCmd').value = Array.isArray(cfg.model_command) ? cfg.model_command.join(' ') : '';
  document.getElementById('emParse').value = cfg.model_parse || 'text';
  document.getElementById('emPrefer').checked = !!cfg.prefer_running_model;
  const env = cfg.env || {};
  document.getElementById('emEnv').value = Object.entries(env).map(([k, v]) => `${k}=${v}`).join('\n');
  modal.classList.add('show');
}

function closeEngineModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('engineModal').classList.remove('show');
}

async function saveEngine() {
  const name = document.getElementById('emName').value.trim();
  const startCmd = document.getElementById('emStart').value.trim();
  const body = {
    display_name: document.getElementById('emDisplay').value.trim() || name,
    start_command: startCmd ? startCmd.split(/\s+/) : [],
    process_name: document.getElementById('emProcess').value.trim(),
    status_port: document.getElementById('emPort').value ? parseInt(document.getElementById('emPort').value, 10) : null,
    model_command: document.getElementById('emModelCmd').value.trim() ? document.getElementById('emModelCmd').value.trim().split(/\s+/) : null,
    model_parse: document.getElementById('emParse').value,
    prefer_running_model: document.getElementById('emPrefer').checked
  };
  const envLines = document.getElementById('emEnv').value.split('\n').map(l => l.trim()).filter(Boolean);
  if (envLines.length) {
    const env = {};
    for (const line of envLines) {
      const i = line.indexOf('=');
      if (i > 0) env[line.slice(0, i).trim()] = line.slice(i + 1).trim();
    }
    body.env = env;
  }
  try {
    const url = engineModalEditing ? `/api/engines/${encodeURIComponent(engineModalEditing)}` : '/api/engines';
    const method = engineModalEditing ? 'PUT' : 'POST';
    const res = await fetch(url, {
      method,
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(engineModalEditing ? body : {name, ...body})
    });
    const d = await res.json();
    if (d.success) {
      showToast(engineModalEditing ? `Engine '${name}' updated` : `Engine '${name}' added`, 'success');
      closeEngineModal();
      setTimeout(fetchEngines, 500);
    } else {
      showToast(d.error || 'Save failed', 'error');
    }
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

async function removeEngine() {
  const name = engineModalEditing;
  if (!name) return;
  if (!confirm(`Remove engine '${name}' from the manager? The engine is stopped first (by PID). Its config entry is deleted; installed software and models are untouched.`)) return;
  try {
    const res = await fetch(`/api/engines/${encodeURIComponent(name)}`, {method: 'DELETE'});
    const d = await res.json();
    if (d.success) {
      showToast(d.message || `Engine '${name}' removed`, 'success');
      closeEngineModal();
      setTimeout(fetchEngines, 500);
    } else {
      showToast(d.error || 'Remove failed', 'error');
    }
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

// ── confirm modal + remove flows (UI pass 4: choice modal) ──
function showConfirm(title, text, note, onOk) {
  document.getElementById('confirmTitle').textContent = title;
  document.getElementById('confirmText').textContent = text;
  document.getElementById('confirmNote').textContent = note || '';
  const btn = document.getElementById('confirmOkBtn');
  btn.onclick = () => { closeConfirmModal(); onOk(); };
  document.getElementById('confirmModal').classList.add('show');
}
function closeConfirmModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('confirmModal').classList.remove('show');
}

let removeTarget = null; // {kind:'engine'|'harness', name, plan}

function closeRemoveModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('removeModal').classList.remove('show');
  const pb = document.getElementById('rmPathBox'); if (pb) pb.style.display = 'none';
  const bp = document.getElementById('rmBrowsePanel'); if (bp) { bp.style.display = 'none'; bp.innerHTML = ''; }
}

function renderRemovePaths(el, paths) {
  if (!paths || !paths.length) { el.innerHTML = ''; return; }
  el.innerHTML = '<div class="rm-paths">' + paths.map(p => p.replace(/&/g,'&amp;').replace(/</g,'&lt;')).join('<br>') + '</div>';
}

async function openRemoveChoice(kind, name) {
  try {
    const url = kind === 'engine'
      ? `/api/engines/${encodeURIComponent(name)}/removal-plan`
      : `/api/harnesses/${encodeURIComponent(name)}/removal-plan`;
    const res = await fetch(url);
    const plan = await res.json();
    if (plan.error) { showToast(plan.error, 'error'); return; }
    removeTarget = {kind, name, plan};
    const label = plan.display_name || name;
    document.getElementById('removeModalTitle').textContent = `Remove '${label}'?`;
    document.getElementById('removeModalText').textContent =
      kind === 'engine'
        ? 'Choose how to remove this engine from LocalMotion.'
        : 'Choose how to remove this harness from LocalMotion.';
    const pathsEl = document.getElementById('removeModalPaths');
    const reasonEl = document.getElementById('rmCompleteReason');
    const warnEl = document.getElementById('removeModalWarn');
    const completeBtn = document.getElementById('rmComplete');
    reasonEl.style.display = 'none';
    warnEl.style.display = 'none';
    if (plan.from_localmotion.paths && plan.from_localmotion.paths.length) {
      renderRemovePaths(pathsEl, plan.from_localmotion.paths);
    } else { pathsEl.innerHTML = ''; }
    const pathBox = document.getElementById('rmPathBox');
    const pathInput = document.getElementById('rmPathInput');
    pathBox.style.display = 'none';
    pathInput.value = '';
    if (plan.completely.available) {
      completeBtn.disabled = false;
      completeBtn.title = '';
      renderRemovePaths(pathsEl, plan.completely.paths && plan.completely.paths.length
        ? plan.completely.paths : plan.from_localmotion.paths);
      // Prefill the default/known install location (macOS only), shown in the modal.
      pathInput.value = plan.completely.default_found || (plan.completely.paths && plan.completely.paths[0]) || '';
      pathBox.style.display = '';
      if (plan.warning) { reasonEl.style.display = ''; reasonEl.textContent = plan.warning; }
    } else if (plan.completely.prompt) {
      // No default found: user enters a path, browses, or cancels.
      completeBtn.disabled = false;
      completeBtn.title = '';
      reasonEl.style.display = '';
      reasonEl.textContent = plan.completely.reason || 'No install path known — enter one, browse, or cancel.';
    } else {
      completeBtn.disabled = true;
      reasonEl.style.display = '';
      reasonEl.textContent = plan.completely.reason || 'Completely is not available for this entry.';
    }
    const fromBtn = document.getElementById('rmFromLM');
    const fromNote = document.getElementById('rmFromNote');
    if (plan.from_localmotion.unavailable_reason) {
      fromBtn.disabled = true;
      fromBtn.style.opacity = '0.45';
      fromNote.style.display = '';
      fromNote.textContent = plan.from_localmotion.unavailable_reason;
    } else {
      fromBtn.disabled = false;
      fromBtn.style.opacity = '';
      fromNote.style.display = 'none';
      fromNote.textContent = '';
    }
    fromBtn.onclick = () => doRemoveFromLocalMotion(kind, name, plan);
    completeBtn.onclick = () => doRemoveCompletely(kind, name, plan);
    document.getElementById('removeModal').classList.add('show');
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

async function doRemoveFromLocalMotion(kind, name, plan) {
  closeRemoveModal();
  try {
    let res;
    if (kind === 'engine') {
      res = await fetch(`/api/engines/${encodeURIComponent(name)}`, {method: 'DELETE'});
    } else {
      res = await fetch(`/api/frameworks/custom/${encodeURIComponent(name)}`, {method: 'DELETE'});
    }
    const d = await res.json();
    if (d.success) {
      showToast(d.message || `'${name}' removed from LocalMotion`, 'success');
      if (kind === 'engine') setTimeout(fetchEngines, 500); else setTimeout(fetchHarnesses, 500);
    } else showToast(d.error || 'Remove failed', 'error');
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

async function doRemoveCompletely(kind, name, plan) {
  // Prompt mode: require an install path (entered or browsed) first.
  const pathBox = document.getElementById('rmPathBox');
  const pathInput = document.getElementById('rmPathInput');
  if (plan.completely.prompt && !pathInput.value.trim()) {
    pathBox.style.display = '';
    pathInput.focus();
    showToast('Enter an install path, browse to it, or cancel (macOS only)', 'info');
    return;
  }
  if (plan.completely.prompt || plan.completely.available) {
    pathBox.style.display = '';
  }
  // Explicit confirm: type the name inline.
  const box = document.getElementById('rmConfirmBox');
  document.getElementById('rmConfirmName').textContent = name;
  const input = document.getElementById('rmConfirmInput');
  const go = document.getElementById('rmConfirmGo');
  input.value = '';
  go.disabled = true;
  input.oninput = () => { go.disabled = input.value.trim() !== name; };
  box.style.display = '';
  go.onclick = () => { box.style.display = 'none'; executeCompleteRemoval(kind, name); };
  input.focus();
}

async function executeCompleteRemoval(kind, name) {
  closeRemoveModal();
  try {
    const pathVal = (document.getElementById('rmPathInput').value || '').trim();
    const res = await fetch(`/api/${kind === 'engine' ? 'engines' : 'harnesses'}/${encodeURIComponent(name)}/remove-complete`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(pathVal ? {target_path: pathVal} : {})});
    const d = await res.json();
    if (d.success) {
      showToast(d.message || `'${name}' completely removed`, 'success');
      if (d.deleted && d.deleted.length) console.log('Deleted:', d.deleted.join(', '));
      if (kind === 'engine') setTimeout(fetchEngines, 500); else setTimeout(fetchHarnesses, 500);
    } else showToast(d.error || 'Complete removal failed', 'error');
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}

function openEngineRemove(name) { openRemoveChoice('engine', name); }
function openHarnessRemove(name) { openRemoveChoice('harness', name); }

// Browse navigator for the removal path (macOS only).
function rmEscape(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }
async function rmBrowseTo(path) {
  const panel = document.getElementById('rmBrowsePanel');
  try {
    const res = await fetch('/api/browse-list?path=' + encodeURIComponent(path));
    const d = await res.json();
    if (d.error) { showToast(d.error, 'error'); return; }
    let html = '<div style="padding:0.3rem 0.5rem; font-size:0.72rem; color:var(--text-muted); word-break:break-all;">' + rmEscape(d.path) + '</div>';
    if (d.parent) html += '<div class="rm-browse-item" data-path="' + rmEscape(d.parent) + '" style="padding:0.25rem 0.5rem; cursor:pointer; font-size:0.8rem;">..</div>';
    for (const dir of d.dirs) {
      html += '<div class="rm-browse-item" data-path="' + rmEscape(dir.path) + '" style="padding:0.25rem 0.5rem; cursor:pointer; font-size:0.8rem;">' + rmEscape(dir.name) + '</div>';
    }
    html += '<div style="padding:0.3rem 0.5rem; border-top:1px solid var(--border);"><button id="rmBrowseSelect" class="btn btn-restart" style="font-size:0.72rem; padding:0.2rem 0.6rem;">Select this folder</button></div>';
    panel.innerHTML = html;
    panel.style.display = '';
    panel.querySelectorAll('.rm-browse-item').forEach(el => { el.onclick = () => rmBrowseTo(el.getAttribute('data-path')); });
    document.getElementById('rmBrowseSelect').onclick = () => {
      document.getElementById('rmPathInput').value = d.path;
      panel.style.display = 'none';
    };
  } catch (e) { showToast('Browse error: ' + e.message, 'error'); }
}
document.addEventListener('DOMContentLoaded', () => {
  const browseBtn = document.getElementById('rmPathBrowse');
  if (browseBtn) browseBtn.onclick = () => {
    const cur = (document.getElementById('rmPathInput').value || '').trim();
    rmBrowseTo(cur || '~');
  };
});

// ── harness settings + custom harnesses (items 8, 9, 11) ────
let harnessMode = null; // 'settings' | 'add'
let harnessTarget = null;

function closeHarnessModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('harnessModal').classList.remove('show');
}

async function openHarnessSettings(fwName, model) {
  harnessMode = 'settings';
  harnessTarget = {fwName, model};
  document.getElementById('harnessModalTitle').textContent = 'Harness Settings';
  document.getElementById('harnessModalSubtitle').textContent = `${fwName} / ${model}`;
  document.getElementById('harnessForm').style.display = 'none';
  document.getElementById('harnessSettingsNote').style.display = 'none';
  const ta = document.getElementById('harnessSettingsContent');
  ta.style.display = '';
  ta.value = 'Loading...';
  document.getElementById('harnessSaveBtn').style.display = '';
  document.getElementById('harnessModal').classList.add('show');
  try {
    const res = await fetch(`/api/frameworks/${encodeURIComponent(fwName)}/models/${encodeURIComponent(model)}/settings`);
    const d = await res.json();
    if (d.success) {
      ta.value = JSON.stringify(d.settings, null, 2);
    } else {
      ta.style.display = 'none';
      document.getElementById('harnessSaveBtn').style.display = 'none';
      const note = document.getElementById('harnessSettingsNote');
      note.style.display = '';
      note.textContent = d.message || d.error || 'No editable settings for this model.';
    }
  } catch (e) { ta.value = ''; }
}

async function saveHarness() {
  if (harnessMode === 'settings') {
    const {fwName, model} = harnessTarget;
    const content = document.getElementById('harnessSettingsContent').value;
    try {
      const res = await fetch(`/api/frameworks/${encodeURIComponent(fwName)}/models/${encodeURIComponent(model)}/settings`, {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({content})
      });
      const d = await res.json();
      if (d.success) {
        showToast(d.message || 'Settings saved', 'success');
        closeHarnessModal();
      } else {
        showToast(d.error || d.message || 'Save failed', 'error');
      }
    } catch (e) { showToast('Error: ' + e.message, 'error'); }
    return;
  }
  if (harnessMode === 'add') {
    const body = {
      name: document.getElementById('hmName').value.trim(),
      display_name: document.getElementById('hmDisplay').value.trim(),
      config_path: document.getElementById('hmPath').value.trim()
    };
    try {
      const res = await fetch('/api/frameworks/custom', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
      });
      const d = await res.json();
      if (d.success) {
        showToast(`Harness '${d.name}' added`, 'success');
        closeHarnessModal();
        if (harnessTarget && harnessTarget.engine && harnessTarget.model) {
          loadModelFrameworks(harnessTarget.engine, harnessTarget.model);
        }
      } else {
        showToast(d.error || 'Add failed', 'error');
      }
    } catch (e) { showToast('Error: ' + e.message, 'error'); }
  }
}

function openAddHarnessModal() {
  harnessMode = 'add';
  harnessTarget = {engine: currentModalEngine, model: currentModalModel};
  document.getElementById('harnessModalTitle').textContent = 'Add Harness';
  document.getElementById('harnessModalSubtitle').textContent = 'Register a harness by its config file path';
  document.getElementById('harnessForm').style.display = '';
  document.getElementById('harnessSettingsContent').style.display = 'none';
  document.getElementById('harnessSettingsNote').style.display = 'none';
  document.getElementById('harnessSaveBtn').style.display = '';
  document.getElementById('hmName').value = '';
  document.getElementById('hmDisplay').value = '';
  document.getElementById('hmPath').value = '';
  document.getElementById('harnessModal').classList.add('show');
}

// ── onboarding hint ─────────────────────────────────────────
function dismissOnboard() {
  const hint = document.getElementById('onboardHint');
  if (hint) hint.style.display = 'none';
  try { localStorage.setItem('lm-onboard-dismissed', '1'); } catch (e) { /* private mode */ }
}
(function () {
  const hint = document.getElementById('onboardHint');
  if (!hint) return;
  try { if (localStorage.getItem('lm-onboard-dismissed') === '1') hint.style.display = 'none'; } catch (e) { /* private mode */ }
})();

async function removeCustomHarness(fwName) {
  // UI pass 4: route through the two-option choice modal (From LocalMotion / Completely)
  openHarnessRemove(fwName);
}

// ── Detection & Tracking catalog ─────────────────────────────
function catEsc(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }

async function openCatalogModal() {
  document.getElementById('catalogModal').classList.add('show');
  await loadCatalog();
}
function closeCatalogModal(event) {
  if (event && event.target !== event.currentTarget) return;
  document.getElementById('catalogModal').classList.remove('show');
}
async function loadCatalog() {
  const body = document.getElementById('catalogBody');
  try {
    const res = await fetch('/api/catalog');
    const d = await res.json();
    renderCatalog(d);
  } catch (e) { body.textContent = 'Error: ' + e.message; }
}
function catBadge(e) {
  if (e.detected) return '<span style="color:var(--ice);">' + catEsc(e.detected_detail) + '</span>';
  return '<span style="color:var(--text-muted);">not detected</span>';
}
function catRow(e, kind) {
  const checked = e.tracked ? 'checked' : '';
  const dis = e.hidden ? 'disabled' : '';
  let actions;
  if (e.hidden) {
    actions = '<button class="btn btn-restart" style="font-size:0.72rem;padding:0.2rem 0.55rem;" onclick="catalogAction(\'' + kind + '\',\'' + catEsc(e.name) + '\',\'unhide\')">Restore</button>';
  } else {
    actions = '<button class="btn btn-restart" style="font-size:0.72rem;padding:0.2rem 0.55rem;" onclick="catalogPoint(\'' + kind + '\',\'' + catEsc(e.name) + '\')">Point to location</button>' +
              '<button class="btn btn-restart" style="font-size:0.72rem;padding:0.2rem 0.55rem;" onclick="catalogAction(\'' + kind + '\',\'' + catEsc(e.name) + '\',\'hide\')">Hide</button>';
  }
  const extra = e.custom_location ? '<div style="color:var(--text-muted);font-size:0.72rem;word-break:break-all;">location: ' + catEsc(e.custom_location) + '</div>' : '';
  const stash = e.stashed ? ' <span style="color:var(--text-muted);font-size:0.72rem;">(settings kept)</span>' : '';
  return '<div style="display:flex;align-items:center;gap:0.6rem;padding:0.45rem 0;border-bottom:1px solid var(--border);' + (e.hidden ? 'opacity:0.6;' : '') + '">' +
    '<input type="checkbox" ' + checked + ' ' + dis + ' onchange="catalogToggle(\'' + kind + '\',\'' + catEsc(e.name) + '\',this)" style="width:16px;height:16px;accent-color:var(--ice);flex-shrink:0;">' +
    '<div style="flex:1;min-width:0;"><div style="font-weight:600;color:var(--text-primary);">' + catEsc(e.display_name) + stash + '</div>' +
    '<div style="color:var(--text-muted);font-size:0.75rem;word-break:break-all;">' + catBadge(e) + '</div>' + extra + '</div>' +
    '<div style="display:flex;gap:0.35rem;flex-shrink:0;">' + actions + '</div></div>';
}
function renderCatalog(d) {
  const body = document.getElementById('catalogBody');
  const eng = d.engines || [], har = d.harnesses || [];
  const visEng = eng.filter(e => !e.hidden), visHar = har.filter(e => !e.hidden);
  const hidEng = eng.filter(e => e.hidden), hidHar = har.filter(e => e.hidden);
  let html = '<div style="font-weight:600;color:var(--text-muted);font-size:0.8rem;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:0.25rem;">Engines</div>';
  html += visEng.map(e => catRow(e, 'engine')).join('') || '<div style="color:var(--text-muted);padding:0.4rem 0;">None.</div>';
  html += '<div style="font-weight:600;color:var(--text-muted);font-size:0.8rem;text-transform:uppercase;letter-spacing:0.05em;margin:1rem 0 0.25rem;">Harnesses</div>';
  html += visHar.map(e => catRow(e, 'harness')).join('') || '<div style="color:var(--text-muted);padding:0.4rem 0;">None.</div>';
  if (hidEng.length || hidHar.length) {
    html += '<details style="margin-top:1rem;"><summary style="cursor:pointer;color:var(--text-muted);font-size:0.8rem;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;">Hidden (' + (hidEng.length + hidHar.length) + ')</summary>';
    html += hidEng.map(e => catRow(e, 'engine')).join('');
    html += hidHar.map(e => catRow(e, 'harness')).join('');
    html += '</details>';
  }
  body.innerHTML = html;
}
async function catalogToggle(kind, name, el) {
  let action;
  if (kind === 'engine') action = el.checked ? 'track' : 'untrack';
  else action = el.checked ? 'retrack' : 'untrack';
  await catalogAction(kind, name, action);
}
async function catalogAction(kind, name, action) {
  try {
    const res = await fetch('/api/catalog', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({kind, name, action})});
    const d = await res.json();
    if (!d.success) { showToast(d.error || 'Action failed', 'error'); await loadCatalog(); return; }
    showToast(name + ': ' + action + ' — ok', 'success');
    await loadCatalog();
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}
function catalogPoint(kind, name) {
  const path = prompt('Absolute path to ' + name + "'s location (binary, app, or config file):");
  if (!path) return;
  catalogSavePoint(kind, name, path.trim());
}
// Deep-link: open the Detection modal on load (#catalog)
if (location.hash === '#catalog') { openCatalogModal(); }

async function catalogSavePoint(kind, name, location) {
  try {
    const res = await fetch('/api/catalog', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({kind, name, action: 'point', location})});
    const d = await res.json();
    if (!d.success) { showToast(d.error || 'Point failed', 'error'); return; }
    showToast('Location saved for ' + name, 'success');
    await loadCatalog();
  } catch (e) { showToast('Error: ' + e.message, 'error'); }
}
</script>

</body>
</html>"""


def main():
    if not CONFIG_PATH.exists():
        print(f"Error: config not found at {CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)

    manager = EngineManager(CONFIG_PATH)
    Handler.manager = manager

    class ReusableHTTPServer(http.server.HTTPServer):
        allow_reuse_address = True

    server = ReusableHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Engine Manager running on http://0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
