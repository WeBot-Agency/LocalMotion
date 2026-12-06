#!/usr/bin/env python3
"""
HuggingFace API wrapper for Engine Manager.
Search, details, file listing, streamed download, slug sanitizing.
"""

import json
import os
import re
import urllib.request
import urllib.error
import urllib.parse

HF_API = "https://huggingface.co/api"
HF_BASE = "https://huggingface.co"
USER_AGENT = "engine-manager/1.0"


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sanitize_slug(model_id):
    """'author/name' -> 'author--name', filesystem-safe."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", model_id.replace("/", "--")).strip("-")


def _matches_library(m, library):
    if not library:
        return True
    lib = (m.get("library_name") or "").lower()
    tags = [str(t).lower() for t in (m.get("tags") or [])]
    return lib == library.lower() or library.lower() in tags


def search_models(query, library=None, sort="downloads", limit=20):
    # The HF API's library param is unreliable, so we filter client-side.
    # Browse (empty query) falls back to the library keyword so results are relevant.
    q = query.strip() if query else (library.upper() if library else "")
    params = {"sort": sort, "limit": max(limit * 3, 30)}
    if q:
        params["search"] = q
    url = f"{HF_API}/models?{urllib.parse.urlencode(params)}"
    data = _get(url, timeout=20)
    results = []
    for m in data or []:
        if not _matches_library(m, library):
            continue
        mid = m.get("id") or ""
        results.append({
            "id": mid,
            "author": mid.split("/")[0] if "/" in mid else "",
            "library": m.get("library_name"),
            "pipeline_tag": m.get("pipeline_tag"),
            "tags": m.get("tags") or [],
            "downloads": m.get("downloads") or 0,
            "likes": m.get("likes") or 0,
            "trending": m.get("trendingScore"),
        })
        if len(results) >= limit:
            break
    return results


def get_model_details(model_id):
    url = f"{HF_API}/models/{urllib.parse.quote(model_id, safe='/')}?blobs=true&files=true&config=true"
    d = _get(url, timeout=40)
    gguf = d.get("gguf") or {}
    config = d.get("config") or {}
    siblings = d.get("siblings") or []
    files = []
    for s in siblings:
        rfilename = s.get("rfilename")
        if not rfilename:
            continue
        size = s.get("size")
        lfs = s.get("lfs")
        if not size and isinstance(lfs, dict):
            size = lfs.get("size")
        files.append({"rfilename": rfilename, "size": size})
    return {
        "id": d.get("id") or model_id,
        "author": d.get("author") or model_id.split("/")[0],
        "library": d.get("library_name"),
        "pipeline_tag": d.get("pipeline_tag"),
        "tags": d.get("tags") or [],
        "downloads": d.get("downloads") or 0,
        "likes": d.get("likes") or 0,
        "gated": d.get("gated"),
        "private": d.get("private"),
        "architecture": gguf.get("architecture") or (config.get("architectures") or [None])[0],
        "context_length": gguf.get("context_length") or config.get("max_position_embeddings"),
        "gguf": gguf,
        "config": config,
        "files": files,
        "chat_template": gguf.get("chat_template") or config.get("chat_template"),
    }


def download_file(model_id, filename, dest_path, progress_cb=None, timeout=60):
    """Stream a file from the HF resolve endpoint.

    progress_cb(bytes_done, total_bytes_or_None) is called periodically.
    Returns the destination path. Raises on failure.
    """
    url = f"{HF_BASE}/{urllib.parse.quote(model_id, safe='/')}/resolve/main/{urllib.parse.quote(filename, safe='/')}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    part_path = dest_path + ".part"
    if os.path.exists(part_path):
        os.unlink(part_path)
    total = None
    done = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = resp.headers.get("Content-Length")
        total = int(total) if total and total.isdigit() else None
        # Also follow the final redirect's length if we got none
        with open(part_path, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total)
    os.replace(part_path, dest_path)
    return dest_path


def format_bytes(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n >= 1073741824:
        return f"{n / 1073741824:.1f} GB"
    if n >= 1048576:
        return f"{n / 1048576:.0f} MB"
    return f"{n / 1024:.0f} KB"
