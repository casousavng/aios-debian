#!/usr/bin/env python3
"""Abstracted AI engine drivers (AGY CLI, OpenCode CLI, OpenAI-compatible/Ollama API)."""
import json
import subprocess
import urllib.request
from pathlib import Path

from i18n import get_config

SUPPORTED_ENGINES = ("agy", "opencode", "openai_api")
DEFAULT_API_BASE = "http://127.0.0.1:11434/v1"
DEFAULT_API_MODEL = "llama3.2"


def get_engine_config() -> dict:
    cfg = get_config()
    eng = cfg.get("ai_engine", "agy")
    if eng not in SUPPORTED_ENGINES:
        eng = "agy"
    return {
        "engine": eng,
        "api_base": (cfg.get("api_base") or DEFAULT_API_BASE).strip(),
        "api_model": (cfg.get("api_model") or DEFAULT_API_MODEL).strip(),
        "api_key": (cfg.get("api_key") or "").strip(),
    }


def detect_installed_engines(env: dict) -> dict:
    out = {"openai_api": True}
    for name in ("agy", "opencode"):
        out[name] = subprocess.call(["which", name], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    return out


def resolve_cli_binary(engine_id: str, env: dict) -> str | None:
    if engine_id == "openai_api":
        return "openai_api"
    candidates = ["agy", "opencode"] if engine_id == "agy" else ["opencode", "agy"]
    for cand in candidates:
        res = subprocess.run(["which", cand], env=env, capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def build_cli_command(
    engine_id: str,
    agent_bin: str,
    prompt: str,
    chat_id: str | None = None,
    mode: str = "auto",
    stream: bool = True,
) -> list[str]:
    bin_name = Path(agent_bin).name
    if engine_id == "opencode" or bin_name == "opencode":
        cmd = [agent_bin, "run"]
        if stream:
            cmd.extend(["--format", "json"])
        cmd.append(prompt)
        return cmd

    # Default AGY CLI contract (preserved 1:1)
    cmd = [agent_bin, "--mode", mode, "--dangerously-skip-permissions"]
    if stream:
        cmd.extend(["--output-format", "stream-json"])
        if chat_id:
            cmd.append("--continue")
    elif chat_id and prompt != "/usage":
        cmd.append("--continue")
    cmd.extend(["-p", prompt])
    return cmd


def parse_agy_stream_line(raw_line: str) -> dict | None:
    raw_line = raw_line.strip()
    if not raw_line:
        return None
    try:
        ev = json.loads(raw_line)
    except Exception:
        return None
    etype = ev.get("event")
    if etype == "step_update":
        su = ev.get("step_update", {})
        stype = su.get("step_type", "")
        delta = su.get("text_delta")
        if delta:
            return {"delta": delta, "tool": su.get("tool_name")}
        if stype and stype not in ("user_input", "agent_response"):
            return {"status": su.get("tool_name") or stype, "tool": su.get("tool_name") or stype}
        if su.get("tool_name"):
            return {"tool": su.get("tool_name")}
    elif etype == "result":
        return {"final": ev.get("result", {}).get("response", "").strip()}
    return None


def parse_opencode_stream_line(raw_line: str) -> dict | None:
    raw_line = raw_line.strip()
    if not raw_line:
        return None
    try:
        ev = json.loads(raw_line)
    except Exception:
        return {"delta": raw_line + "\n"}
    etype = ev.get("type", "")
    if etype == "text":
        txt = ev.get("part", {}).get("text") or ev.get("text") or ""
        if txt:
            return {"delta": txt}
    elif etype in ("tool_use", "step_start"):
        name = ev.get("part", {}).get("tool") or ev.get("tool") or etype
        return {"status": name, "tool": name}
    return None


def parse_openai_sse_line(raw_line: str) -> str | None:
    line = raw_line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
        return obj.get("choices", [{}])[0].get("delta", {}).get("content") or None
    except Exception:
        return None


def stream_openai_compatible(prompt: str, cfg: dict, history_msgs: list[dict] | None = None):
    base = cfg["api_base"].rstrip("/")
    url = f"{base}/chat/completions"
    msgs = list(history_msgs or []) + [{"role": "user", "content": prompt}]
    body = json.dumps({"model": cfg["api_model"], "messages": msgs, "stream": True}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        for raw in resp:
            delta = parse_openai_sse_line(raw.decode("utf-8", errors="ignore"))
            if delta:
                yield delta
