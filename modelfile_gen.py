#!/usr/bin/env python3
"""
Modelfile / config generation for HuggingFace-downloaded models.
Detects architecture/template/capabilities from HF metadata.
"""

import json
import os

DEFAULT_CTX = 65536

def detect_template(architecture, tags):
    arch = (architecture or "").lower()
    tags_l = " ".join(tags or []).lower()
    if "qwen" in arch or "qwen" in tags_l:
        return "qwen"
    if "llama" in arch:
        return "llama"
    if "mistral" in arch or "mixtral" in arch:
        return "mistral"
    if "gemma" in arch:
        return "gemma"
    if "phi" in arch:
        return "phi"
    return "chatml"


def detect_capabilities(tags, pipeline_tag):
    tags_l = " ".join(tags or []).lower()
    pt = (pipeline_tag or "").lower()
    multimodal = (
        "image" in tags_l or "vision" in tags_l or "multimodal" in tags_l
        or "text-to-image" in pt or "image-text" in pt or "vision" in pt
    )
    return {
        "tools": "tools" in tags_l or "tool-use" in tags_l or "tool-calling" in tags_l,
        "thinking": "thinking" in tags_l or "reasoning" in tags_l,
        "multimodal": multimodal,
    }


def _default_template(template_name):
    """Safe ChatML-style Ollama template (matches ollama's documented syntax)."""
    return (
        "{{- if .System }}<|im_start|>system\n{{ .System }}<|im_end|>\n{{- end }}\n"
        "{{- range .Messages }}<|im_start|>{{ .Role }}\n{{ .Content }}<|im_end|>\n{{- end }}\n"
        "{{- if .AddGenerationPrompt }}<|im_start|>assistant\n{{- end }}"
    )


def generate_ollama_modelfile(model_path, details, overrides=None):
    """Generate an Ollama Modelfile for a downloaded model."""
    overrides = overrides or {}
    gguf = details.get("gguf") or {}
    ctx = overrides.get("num_ctx") or details.get("context_length") or gguf.get("context_length") or DEFAULT_CTX
    try:
        ctx = int(ctx)
    except (TypeError, ValueError):
        ctx = DEFAULT_CTX

    template_name = detect_template(details.get("architecture"), details.get("tags"))
    # The GGUF's embedded chat_template often contains raw newlines that break
    # Ollama's Go template parser; always use the safe default. Users can edit.
    chat_template = _default_template(template_name)

    lines = [f"FROM {model_path}", ""]
    lines.append(f"PARAMETER num_ctx {ctx}")
    lines.append(f"PARAMETER num_predict {overrides.get('num_predict', 2048)}")
    lines.append(f"PARAMETER temperature {overrides.get('temperature', 0.8)}")
    lines.append(f"PARAMETER top_k {overrides.get('top_k', 40)}")
    lines.append(f"PARAMETER top_p {overrides.get('top_p', 0.9)}")
    lines.append(f"PARAMETER repeat_penalty {overrides.get('repeat_penalty', 1.1)}")

    if details.get("pipeline_tag") in ("text-to-image",):
        pass  # text-to-image not supported by Ollama; caller warns

    system = overrides.get("system")
    if system:
        lines.append("")
        lines.append(f'SYSTEM """{system}"""')

    lines.append("")
    lines.append("TEMPLATE \"\"\"")
    lines.append(chat_template)
    lines.append("\"\"\"")

    return "\n".join(lines) + "\n"


def generate_mlx_config(model_path, details, overrides=None):
    """Generate an MLX server config dict (not written unless requested)."""
    overrides = overrides or {}
    gguf = details.get("gguf") or {}
    return {
        "model_path": model_path,
        "architecture": details.get("architecture"),
        "context_length": overrides.get("num_ctx") or details.get("context_length") or gguf.get("context_length") or DEFAULT_CTX,
        "framework": "mlx",
        "capabilities": detect_capabilities(details.get("tags"), details.get("pipeline_tag")),
    }


def detect_model_capabilities(tags, config):
    return detect_capabilities(tags, (config or {}).get("pipeline_tag"))
