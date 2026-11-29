#!/usr/bin/env python3
"""Lightweight Speech-to-Text (STT) engine: Cloud Whisper API (0 MB) + optional local whisper.cpp."""
import json
import os
import shutil
import subprocess
import urllib.request
import uuid
from pathlib import Path

from i18n import get_config, get_lang

DEFAULT_STT_BASE = "https://api.groq.com/openai/v1"
DEFAULT_STT_MODEL = "whisper-large-v3-turbo"
LOCAL_MODEL_PATH = Path.home() / ".ai-os" / "models" / "ggml-base.bin"


def get_stt_config() -> dict:
    cfg = get_config()
    mode = cfg.get("stt_mode", "api")
    if mode not in ("api", "local"):
        mode = "api"
    key = (cfg.get("stt_api_key") or "").strip()
    if not key and (cfg.get("stt_api_base") or DEFAULT_STT_BASE).strip().rstrip("/") == (cfg.get("api_base") or "").strip().rstrip("/"):
        key = (cfg.get("api_key") or "").strip()
    return {
        "stt_mode": mode,
        "stt_api_base": (cfg.get("stt_api_base") or DEFAULT_STT_BASE).strip(),
        "stt_api_model": (cfg.get("stt_api_model") or DEFAULT_STT_MODEL).strip(),
        "stt_api_key": key,
        "stt_lang": (cfg.get("stt_lang") or get_lang()).strip(),
    }


def detect_stt_status() -> dict:
    rec = shutil.which("pw-record") or shutil.which("parecord")
    local_bin = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    return {
        "recorder": bool(rec),
        "local_bin": bool(local_bin),
        "local_model": LOCAL_MODEL_PATH.exists(),
        "local_ready": bool(local_bin and LOCAL_MODEL_PATH.exists()),
    }


def build_multipart_whisper(wav_bytes: bytes, filename: str, model: str, language: str = "pt") -> tuple[bytes, str]:
    boundary = f"----AIOSBoundary{uuid.uuid4().hex}"
    parts = []
    for name, val in (("model", model), ("language", language), ("response_format", "json")):
        if not val:
            continue
        parts.append((
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n"
        ).encode("utf-8"))
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_audio(wav_path: str, cfg: dict | None = None) -> dict:
    cfg = cfg or get_stt_config()
    p = Path(wav_path)
    if not p.exists() or p.stat().st_size < 128:
        return {"ok": False, "error": "empty audio"}

    if cfg["stt_mode"] == "local":
        local_bin = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
        if not local_bin or not LOCAL_MODEL_PATH.exists():
            return {"ok": False, "error": "whisper.cpp or ggml-base.bin missing"}
        try:
            r = subprocess.run(
                [local_bin, "-m", str(LOCAL_MODEL_PATH), "-l", cfg["stt_lang"], "-nt", "-f", str(p)],
                capture_output=True, text=True, timeout=60,
            )
            txt = " ".join(r.stdout.split()).strip()
            return {"ok": r.returncode == 0 and bool(txt), "text": txt, "error": r.stderr.strip() if r.returncode != 0 else ""}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if not cfg.get("stt_api_key"):
        return {"ok": False, "error": "API key missing"}

    url = f"{cfg['stt_api_base'].rstrip('/')}/audio/transcriptions"
    body, ctype = build_multipart_whisper(p.read_bytes(), p.name, cfg["stt_api_model"], cfg["stt_lang"])
    headers = {
        "Content-Type": ctype,
        "Authorization": f"Bearer {cfg['stt_api_key']}",
        "User-Agent": "AI-OS/1.0",
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return {"ok": True, "text": (data.get("text") or "").strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}
