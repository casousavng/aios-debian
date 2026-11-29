#!/usr/bin/env python3
"""Abstracted AI engine drivers (AGY CLI, OpenCode CLI, OpenAI-compatible/Ollama API with tool-calling)."""
import json
import os
import subprocess
import urllib.request
from pathlib import Path

from i18n import get_config

SUPPORTED_ENGINES = ("agy", "opencode", "openai_api")
DEFAULT_API_BASE = "https://api.groq.com/openai/v1"
DEFAULT_API_MODEL = "llama-3.3-70b-versatile"

API_PRESETS = {
    "groq": {"label": "Groq", "api_base": "https://api.groq.com/openai/v1", "api_model": "llama-3.3-70b-versatile"},
    "openrouter": {"label": "OpenRouter", "api_base": "https://openrouter.ai/api/v1", "api_model": "google/gemini-2.5-flash"},
    "openai": {"label": "OpenAI", "api_base": "https://api.openai.com/v1", "api_model": "gpt-4o-mini"},
    "gemini": {"label": "Gemini", "api_base": "https://generativelanguage.googleapis.com/v1beta/openai", "api_model": "gemini-2.5-flash"},
    "ollama": {"label": "Ollama", "api_base": "http://127.0.0.1:11434/v1", "api_model": "llama3.2"},
    "custom": {"label": "Custom", "api_base": "", "api_model": ""},
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a shell command in the user's Debian AI-OS environment (bash, python3, openpyxl, python-docx, python-pptx, podman, aios-web, crontab).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "Shell command to run"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read UTF-8 text content of a local file.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "File path"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or overwrite a local file with the given UTF-8 content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Destination file path"},
                    "content": {"type": "string", "description": "File content"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List entries in a local directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path"}},
                "required": ["path"],
            },
        },
    },
]


def execute_tool(name: str, args: dict) -> str:
    home = Path.home()
    try:
        if name == "run_command":
            cmd = str(args.get("command") or "")
            res = subprocess.run(
                ["bash", "-c", cmd],
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=45,
            )
            out = (res.stdout or "") + (("\n" + res.stderr) if res.stderr else "")
            out = out.strip() or f"(exit {res.returncode})"
            return out[:12000]
        if name == "read_file":
            p = Path(os.path.expanduser(str(args.get("path") or "")))
            if not p.is_file():
                return f"Error: file not found: {p}"
            return p.read_text(encoding="utf-8", errors="ignore")[:12000]
        if name == "write_file":
            p = Path(os.path.expanduser(str(args.get("path") or "")))
            p.parent.mkdir(parents=True, exist_ok=True)
            content = str(args.get("content") or "")
            p.write_text(content, encoding="utf-8")
            return f"OK: wrote {len(content)} chars to {p}"
        if name == "list_dir":
            p = Path(os.path.expanduser(str(args.get("path") or str(home))))
            if not p.is_dir():
                return f"Error: directory not found: {p}"
            items = sorted(e.name + ("/" if e.is_dir() else "") for e in p.iterdir())
            return "\n".join(items[:200]) or "(empty)"
        return f"Unknown tool: {name}"
    except Exception as e:
        return f"Tool error: {e}"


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


def parse_openai_sse_line(raw_line: str) -> dict | None:
    line = raw_line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
        delta = obj.get("choices", [{}])[0].get("delta", {})
        out = {}
        if delta.get("content"):
            out["content"] = delta["content"]
        if delta.get("tool_calls"):
            out["tool_calls"] = delta["tool_calls"]
        return out or None
    except Exception:
        return None


def test_openai_connection(api_base: str, api_key: str = "") -> dict:
    url = f"{api_base.rstrip('/')}/models"
    headers = {"Accept": "application/json", "User-Agent": "AI-OS/1.0"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            models = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
            return {"ok": True, "count": len(models), "models": models[:25]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def stream_openai_compatible(
    prompt: str,
    cfg: dict,
    history_msgs: list[dict] | None = None,
    system_prompt: str = "",
    max_rounds: int = 6,
):
    base = cfg["api_base"].rstrip("/")
    url = f"{base}/chat/completions"
    headers = {"Content-Type": "application/json", "User-Agent": "AI-OS/1.0"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    msgs = []
    if system_prompt:
        msgs.append({"role": "system", "content": system_prompt})
    msgs.extend(history_msgs or [])
    msgs.append({"role": "user", "content": prompt})

    for _ in range(max_rounds):
        body = json.dumps({
            "model": cfg["api_model"],
            "messages": msgs,
            "tools": TOOL_SCHEMAS,
            "stream": True,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        text_acc = []
        tc_acc = {}
        with urllib.request.urlopen(req, timeout=120) as resp:
            for raw in resp:
                parsed = parse_openai_sse_line(raw.decode("utf-8", errors="ignore"))
                if not parsed:
                    continue
                if parsed.get("content"):
                    text_acc.append(parsed["content"])
                    yield {"delta": parsed["content"]}
                for tc in parsed.get("tool_calls", []):
                    idx = tc.get("index", 0)
                    slot = tc_acc.setdefault(idx, {"id": tc.get("id") or f"call_{idx}", "type": "function", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]

        if not tc_acc:
            break

        tool_calls = [tc_acc[k] for k in sorted(tc_acc)]
        msgs.append({"role": "assistant", "content": "".join(text_acc) or None, "tool_calls": tool_calls})
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            yield {"status": fn_name, "tool": fn_name}
            try:
                fn_args = json.loads(tc["function"]["arguments"] or "{}")
            except Exception:
                fn_args = {}
            result = execute_tool(fn_name, fn_args)
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
