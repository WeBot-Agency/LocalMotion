#!/usr/bin/env python3
"""
Framework detection and model registry operations for Engine Manager.
Provides functions to detect installed frameworks, list registered models,
and add/remove models from framework configurations.
"""

import json
import os
import subprocess
from pathlib import Path


def detect_frameworks(custom=None):
    """
    Scan for installed frameworks and return a dict of framework configs.
    `custom` (optional) merges user-registered harnesses from config.json:
    { name: { "display_name": str, "config_path": str } }.
    Returns: { framework_name: { "config_path": str, "display_name": str } }
    """
    frameworks = {}

    # Check common framework home directories
    framework_paths = {
        "pi": {"dir": os.path.expanduser("~/.pi"), "config": "agent/models.json", "display": "Pi"},
        "omlx": {"dir": os.path.expanduser("~/.omlx"), "config": "model_settings.json", "display": "OpenLMX"},
    }

    for name, info in framework_paths.items():
        config_path = os.path.join(info["dir"], info["config"])
        if os.path.isdir(info["dir"]):
            frameworks[name] = {
                "config_path": config_path,
                "display_name": info["display"],
            }

    # OpenMausBot is an agent app, not a model runtime: lifecycle-only harness
    # (start/stop/restart + status). No model registry, no config file.
    if os.path.isdir("/Applications/OpenMausBot.app"):
        frameworks["openmausbot"] = {
            "config_path": None,
            "display_name": "OpenMausBot",
            "lifecycle_only": True,
        }

    # Ollama is different - check for running process or binary
    try:
        result = subprocess.run(["which", "ollama"], capture_output=True, text=True)
        if result.returncode == 0:
            frameworks["ollama"] = {
                "config_path": os.path.expanduser("~/.ollama/models"),
                "display_name": "Ollama",
            }
    except Exception:
        pass

    # User-registered harnesses (custom config paths; item 9 of the checklist:
    # add paths to settings/config files when auto-detection is not possible)
    for name, info in (custom or {}).items():
        if name in frameworks:
            continue
        config_path = (info or {}).get("config_path")
        if config_path:
            frameworks[name] = {
                "config_path": config_path,
                "display_name": (info or {}).get("display_name") or name,
                "custom": True,
            }

    return frameworks


def get_framework_models(framework_name, config_path):
    """
    List models registered in a framework.
    Returns: list of model name strings
    """
    models = []

    if framework_name == "ollama":
        try:
            result = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n")[1:]:
                    if line.strip():
                        name = line.split()[0]
                        models.append(name)
        except Exception:
            pass
    else:
        if framework_name == "pi":
            # Pi: read provider blocks from agent/models.json
            if os.path.isfile(config_path):
                try:
                    with open(config_path) as f:
                        data = json.load(f)
                    for pname, prov in (data.get("providers") or {}).items():
                        for mod in prov.get("models") or []:
                            mid = mod.get("id") if isinstance(mod, dict) else None
                            if mid:
                                models.append(f"{pname}/{mid}")
                except (json.JSONDecodeError, IOError):
                    pass
            return models
        # For omlx, try to read model_settings.json
        if config_path and os.path.isfile(config_path):
            try:
                with open(config_path) as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    if "models" in data and isinstance(data["models"], dict):
                        models = list(data["models"].keys())
                    elif all(isinstance(v, dict) or isinstance(v, str) for v in data.values()):
                        models = list(data.keys())
                elif isinstance(data, list):
                    for item in data:
                        if isinstance(item, str):
                            models.append(item)
                        elif isinstance(item, dict) and "name" in item:
                            models.append(item["name"])
            except (json.JSONDecodeError, IOError):
                pass

    return models


def add_model_to_framework(framework_name, model_name, model_path, engine_name=None, custom=None):
    """
    Add a model to a framework's registry.
    Returns: { "success": bool, "message": str }
    """
    frameworks = detect_frameworks(custom=custom)

    if framework_name not in frameworks:
        return {"success": False, "message": f"Framework '{framework_name}' not found"}

    framework = frameworks[framework_name]
    config_path = framework["config_path"]

    if framework_name == "ollama":
        # Ollama: register from a local Modelfile via `ollama create`.
        # No registry pulls (Ian, 2026-12-06): downloads go through the
        # Hugging Face flow, which generates a Modelfile and creates the model.
        model_path = os.path.expanduser(model_path or "")
        if not model_path or not os.path.isfile(model_path):
            return {"success": False, "message": "A Modelfile path is required (create or pick one, then Add)"}
        try:
            result = subprocess.run(
                ["ollama", "create", model_name, "-f", model_path],
                capture_output=True, text=True, timeout=600
            )
            if result.returncode == 0:
                return {"success": True, "message": f"Model '{model_name}' created in Ollama from Modelfile"}
            return {"success": False, "message": result.stderr.strip() or "ollama create failed"}
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "Timeout creating model"}
        except Exception as e:
            return {"success": False, "message": str(e)}
    else:
        if framework_name == "pi":
            return _pi_add_model(model_name, engine_name)
        # For omlx: write to model_settings.json
        data = {}
        if os.path.isfile(config_path):
            try:
                with open(config_path) as f:
                    data = json.load(f)
            except Exception:
                data = {"models": {}}

        if isinstance(data, dict) and "models" not in data:
            data["models"] = {}

        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            data["models"][model_name] = {"path": model_path}
            try:
                os.makedirs(os.path.dirname(config_path), exist_ok=True)
                with open(config_path, "w") as f:
                    json.dump(data, f, indent=2)
                return {"success": True, "message": f"Model '{model_name}' added to {framework['display_name']}"}
            except Exception as e:
                return {"success": False, "message": str(e)}

        return {"success": False, "message": "Could not update framework config"}


_PI_ENGINE_PROVIDER = {
    "ollama": "ollama",
    "kapitsa": "kapista",
    "mlxlm": "mlxlm",
    "llamacpp": "local-122b",
    "prism": "local-122b",
    "omlx": "omlx",
}


def _pi_add_model(model_name, engine_name):
    """Add a model to Pi's agent/models.json + settings.json."""
    home = os.path.expanduser("~/.pi/agent")
    models_path = os.path.join(home, "models.json")
    settings_path = os.path.join(home, "settings.json")
    provider = _PI_ENGINE_PROVIDER.get(engine_name or "", engine_name or "ollama")
    # Model id in Pi matches the engine-served id (strip ollama :latest suffix handling: keep as-is)
    model_id = model_name

    with open(models_path) as f:
        data = json.load(f)
    providers = data.setdefault("providers", {})
    prov = providers.get(provider)
    if prov is None:
        return {"success": False, "message": f"Pi provider '{provider}' not found in models.json; cannot add model"}
    models = prov.setdefault("models", [])
    if any((m.get("id") == model_id) for m in models if isinstance(m, dict)):
        return {"success": True, "message": f"Model '{provider}/{model_id}' already in Pi"}
    models.append({
        "id": model_id,
        "name": model_id,
        "reasoning": True,
        "supportsTools": True,
        "input": ["text", "image"],
        "contextWindow": 262144,
        "maxTokens": 32768,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    })
    with open(models_path, "w") as f:
        json.dump(data, f, indent=2)

    settings = {}
    if os.path.isfile(settings_path):
        try:
            with open(settings_path) as f:
                settings = json.load(f)
        except Exception:
            settings = {}
    key = f"{provider}/{model_id}"
    settings.setdefault("modelThinkingLevels", {})[key] = "low"
    settings.setdefault("compaction", {}).setdefault("modelOverrides", {})[key] = {"reserveTokens": 78642}
    enabled = settings.setdefault("enabledModels", [])
    if key not in enabled:
        enabled.append(key)
    with open(settings_path, "w") as f:
        json.dump(settings, f, indent=2)
    return {"success": True, "message": f"Model '{key}' added to Pi (models.json + settings.json)"}


def remove_model_from_framework(framework_name, model_name, engine_name=None, custom=None):
    """
    Remove a model from a framework's registry.
    Returns: { "success": bool, "message": str }
    """
    frameworks = detect_frameworks(custom=custom)

    if framework_name not in frameworks:
        return {"success": False, "message": f"Framework '{framework_name}' not found"}

    framework = frameworks[framework_name]
    config_path = framework["config_path"]

    if framework_name == "ollama":
        # Ollama: remove the model
        try:
            result = subprocess.run(
                ["ollama", "rm", model_name],
                capture_output=True, text=True, timeout=60
            )
            if result.returncode == 0:
                return {"success": True, "message": f"Model '{model_name}' removed from Ollama"}
            return {"success": False, "message": result.stderr.strip() or "Failed to remove model"}
        except Exception as e:
            return {"success": False, "message": str(e)}
    else:
        if framework_name == "pi":
            # model_name may be "provider/id" or a bare id; a bare id is
            # resolved via the engine's provider mapping, then all providers.
            home = os.path.expanduser("~/.pi/agent")
            models_path = os.path.join(home, "models.json")
            settings_path = os.path.join(home, "settings.json")
            with open(models_path) as f:
                data = json.load(f)
            providers = data.get("providers") or {}
            if "/" in model_name:
                provider, model_id = model_name.split("/", 1)
                prov_names = [provider] if provider in providers else []
            else:
                model_id = model_name
                prov_names = []
                if engine_name:
                    mapped = _PI_ENGINE_PROVIDER.get(engine_name, engine_name)
                    if mapped in providers:
                        prov_names = [mapped]
                if not prov_names:
                    prov_names = list(providers.keys())
            for provider in prov_names:
                prov = providers.get(provider)
                if not prov:
                    continue
                before = len(prov.get("models") or [])
                prov["models"] = [m for m in prov.get("models") or [] if not (isinstance(m, dict) and m.get("id") == model_id)]
                if len(prov["models"]) == before:
                    continue
                with open(models_path, "w") as f:
                    json.dump(data, f, indent=2)
                if os.path.isfile(settings_path):
                    try:
                        with open(settings_path) as f:
                            s = json.load(f)
                        key = f"{provider}/{model_id}"
                        s.get("modelThinkingLevels", {}).pop(key, None)
                        s.get("compaction", {}).get("modelOverrides", {}).pop(key, None)
                        s["enabledModels"] = [x for x in s.get("enabledModels", []) if x != key]
                        with open(settings_path, "w") as f:
                            json.dump(s, f, indent=2)
                    except Exception:
                        pass
                return {"success": True, "message": f"Model '{provider}/{model_id}' removed from Pi"}
            return {"success": False, "message": f"Model '{model_name}' not found in Pi"}
        # For omlx: remove from model_settings.json
        if not os.path.isfile(config_path):
            return {"success": False, "message": "Config file not found"}
        try:
            with open(config_path) as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                if model_name in data["models"]:
                    del data["models"][model_name]
                    with open(config_path, "w") as f:
                        json.dump(data, f, indent=2)
                    return {"success": True, "message": f"Model '{model_name}' removed from {framework['display_name']}"}
                return {"success": False, "message": "Model not found in framework"}
            return {"success": False, "message": "Could not read framework config"}
        except Exception as e:
            return {"success": False, "message": str(e)}


def get_framework_model_settings(framework_name, config_path, model_name):
    """
    Return the per-model settings JSON node for a harness model.
    Returns: { "success": bool, "settings": {...}, ... } or { "success": False, "message": str }
    """
    if framework_name == "ollama":
        return {"success": False, "message": "Ollama model settings are managed via the Modelfile (View/Edit Model File)"}
    if framework_name == "pi":
        if not os.path.isfile(config_path):
            return {"success": False, "message": "Config file not found"}
        try:
            with open(config_path) as f:
                data = json.load(f)
            providers = data.get("providers") or {}
            if "/" in model_name:
                prov_name, model_id = model_name.split("/", 1)
                candidates = [(prov_name, providers.get(prov_name))]
            else:
                model_id = model_name
                candidates = list(providers.items())
            for prov_name, prov in candidates:
                if not isinstance(prov, dict):
                    continue
                for mod in prov.get("models") or []:
                    if isinstance(mod, dict) and mod.get("id") == model_id:
                        return {"success": True, "provider": prov_name, "settings": mod}
            return {"success": False, "message": f"Model '{model_name}' not found in Pi"}
        except (json.JSONDecodeError, IOError) as e:
            return {"success": False, "message": str(e)}
    # generic (omlx + custom harnesses): JSON config with a "models" dict
    if not os.path.isfile(config_path):
        return {"success": False, "message": "Config file not found"}
    try:
        with open(config_path) as f:
            data = json.load(f)
        models = data.get("models") if isinstance(data, dict) else None
        if isinstance(models, dict) and model_name in models:
            return {"success": True, "settings": models[model_name]}
        return {"success": False, "message": f"Model '{model_name}' not found in {framework_name} config"}
    except (json.JSONDecodeError, IOError) as e:
        return {"success": False, "message": str(e)}


def set_framework_model_settings(framework_name, config_path, model_name, settings):
    """
    Write the per-model settings JSON node for a harness model.
    `settings` must be a dict. Returns { "success": bool, "message": str }.
    """
    if framework_name == "ollama":
        return {"success": False, "message": "Ollama model settings are managed via the Modelfile (View/Edit Model File)"}
    if not isinstance(settings, dict):
        return {"success": False, "message": "settings must be a JSON object"}
    if framework_name == "pi":
        if not os.path.isfile(config_path):
            return {"success": False, "message": "Config file not found"}
        try:
            with open(config_path) as f:
                data = json.load(f)
            providers = data.get("providers") or {}
            if "/" in model_name:
                prov_name, model_id = model_name.split("/", 1)
                candidates = [(prov_name, providers.get(prov_name))]
            else:
                model_id = model_name
                candidates = list(providers.items())
            for prov_name, prov in candidates:
                if not isinstance(prov, dict):
                    continue
                for i, mod in enumerate(prov.get("models") or []):
                    if isinstance(mod, dict) and mod.get("id") == model_id:
                        merged = dict(settings)
                        merged.setdefault("id", model_id)
                        prov["models"][i] = merged
                        with open(config_path, "w") as f:
                            json.dump(data, f, indent=2)
                        return {"success": True, "message": f"Model '{prov_name}/{model_id}' settings updated in Pi"}
            return {"success": False, "message": f"Model '{model_name}' not found in Pi"}
        except (json.JSONDecodeError, IOError) as e:
            return {"success": False, "message": str(e)}
    # generic (omlx + custom harnesses)
    if not os.path.isfile(config_path):
        return {"success": False, "message": "Config file not found"}
    try:
        with open(config_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"success": False, "message": "Could not read framework config"}
        models = data.setdefault("models", {})
        if not isinstance(models, dict):
            return {"success": False, "message": "Could not read framework config"}
        models[model_name] = settings
        with open(config_path, "w") as f:
            json.dump(data, f, indent=2)
        return {"success": True, "message": f"Model '{model_name}' settings updated in {framework_name}"}
    except (json.JSONDecodeError, IOError) as e:
        return {"success": False, "message": str(e)}


def get_framework_config_path(framework_name):
    """Return path to a framework's main config file."""
    frameworks = detect_frameworks()
    if framework_name in frameworks:
        return frameworks[framework_name]["config_path"]
    return None


if __name__ == "__main__":
    # Test
    frameworks = detect_frameworks()
    print(f"Detected frameworks: {list(frameworks.keys())}")
    for name, info in frameworks.items():
        print(f"  {name}: {info['display_name']} ({info['config_path']})")
        models = get_framework_models(name, info["config_path"])
        print(f"    Models: {len(models)}")
