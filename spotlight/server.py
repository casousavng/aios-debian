#!/usr/bin/env python3
import base64
import fcntl
import json
import os
import pty
import re
import select
import struct
import subprocess
import termios
import threading
import time
import uuid
import datetime
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import psutil
import uvicorn
from i18n import get_lang, is_dangerous_prompt, t, update_config
from engines import (
    SUPPORTED_ENGINES,
    build_cli_command,
    detect_installed_engines,
    get_engine_config,
    parse_agy_stream_line,
    parse_opencode_stream_line,
    resolve_cli_binary,
    stream_openai_compatible,
    test_openai_connection,
)
from stt import detect_stt_status, get_stt_config, transcribe_audio

app = FastAPI()
BASE_DIR = Path("/opt/ai-os/spotlight")
HOME = Path.home()
CHATS_DIR = HOME / ".ai-os" / "chats"
LOGS_DIR = HOME / ".ai-os" / "logs"
CHATS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

class PromptRequest(BaseModel):
    prompt: str
    chat_id: str | None = None
    confirmed: bool = False

def get_wifi_status() -> str:
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
            stderr=subprocess.DEVNULL, text=True
        )
        for line in out.splitlines():
            if line.startswith("yes:"):
                return line.split(":", 1)[1] or "Wi-Fi"
        dev_out = subprocess.check_output(
            ["nmcli", "-t", "-f", "TYPE,STATE", "dev"],
            stderr=subprocess.DEVNULL, text=True
        )
        for line in dev_out.splitlines():
            if ":connected" in line:
                return "Online"
        return "Offline"
    except Exception:
        return "N/D"

@app.get("/", response_class=HTMLResponse)
def index():
    return (BASE_DIR / "index.html").read_text(encoding="utf-8")

@app.get("/api/status")
def status():
    bat = psutil.sensors_battery()
    bat_str = f"{int(bat.percent)}%" if bat else "AC"
    now = datetime.datetime.now().strftime("%H:%M")
    notif_count = len(NOTIF_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()) if NOTIF_LOG.exists() else 0
    return {"battery": bat_str, "wifi": get_wifi_status(), "time": now, "alerts": notif_count}

@app.get("/api/chats")
def list_chats():
    files = sorted(CHATS_DIR.glob("*.md"), reverse=True)
    return [{"id": f.stem, "title": f.stem} for f in files[:25]]

@app.get("/api/chats/{chat_id}")
def read_chat(chat_id: str):
    path = CHATS_DIR / f"{chat_id}.md"
    if not path.exists():
        return {"content": ""}
    return {"content": path.read_text(encoding="utf-8")}


_MODELS_CACHE = None
_AUTH_SESSION = {"pid": None, "fd": None, "browser_pid": None}
AGY_DIR = HOME / ".gemini" / "antigravity-cli"
AGY_TOKEN = AGY_DIR / "antigravity-oauth-token"


class AuthCodeRequest(BaseModel):
    code: str


class WifiConnectRequest(BaseModel):
    ssid: str
    password: str = ""


@app.get("/api/net/wifi")
def list_wifi():
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi", "list"],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        )
        seen = set()
        nets = []
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and parts[1] and parts[1] not in seen:
                seen.add(parts[1])
                nets.append({"active": parts[0] == "yes", "ssid": parts[1], "signal": parts[2]})
        return nets[:6]
    except Exception:
        return []


@app.post("/api/net/wifi")
def connect_wifi(req: WifiConnectRequest):
    cmd = ["nmcli", "dev", "wifi", "connect", req.ssid]
    if req.password:
        cmd.extend(["password", req.password])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return {"ok": proc.returncode == 0, "msg": proc.stdout.strip() or proc.stderr.strip()}


@app.post("/api/net/bt_toggle")
def toggle_bt():
    try:
        show = subprocess.check_output(["bluetoothctl", "show"], text=True, stderr=subprocess.DEVNULL)
        powered = "Powered: yes" in show
        subprocess.run(["bluetoothctl", "power", "off" if powered else "on"], capture_output=True)
        return {"ok": True, "powered": not powered}
    except Exception:
        return {"ok": False, "powered": False}


class AudioSinkRequest(BaseModel):
    id: int


class BtDeviceRequest(BaseModel):
    mac: str


@app.get("/api/audio/sinks")
def list_audio_sinks():
    try:
        out = subprocess.check_output(["wpctl", "status"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        sinks = []
        in_sinks = False
        for line in out.splitlines():
            if "Sinks:" in line:
                in_sinks = True
                continue
            if in_sinks:
                if not line.strip() or ("Sources:" in line or "Filters:" in line or "Streams:" in line or "Video" in line):
                    break
                m = re.search(r"([*])?\s*(\d+)\.\s+(.+?)\s*(?:\[vol:|$)", line)
                if m:
                    sinks.append({"default": bool(m.group(1)), "id": int(m.group(2)), "name": m.group(3).strip()})
        return sinks[:6]
    except Exception:
        return []


@app.post("/api/audio/default")
def set_audio_default(req: AudioSinkRequest):
    proc = subprocess.run(["wpctl", "set-default", str(req.id)], capture_output=True)
    return {"ok": proc.returncode == 0}


@app.get("/api/bt/devices")
def list_bt_devices():
    try:
        out = subprocess.check_output(["bluetoothctl", "devices", "Paired"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        devs = []
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0] == "Device":
                mac, name = parts[1], parts[2]
                info = subprocess.check_output(["bluetoothctl", "info", mac], text=True, stderr=subprocess.DEVNULL, timeout=2)
                devs.append({"mac": mac, "name": name, "connected": "Connected: yes" in info})
        return devs[:5]
    except Exception:
        return []


@app.post("/api/bt/connect")
def connect_bt_device(req: BtDeviceRequest):
    try:
        info = subprocess.check_output(["bluetoothctl", "info", req.mac], text=True, stderr=subprocess.DEVNULL, timeout=2)
        action = "disconnect" if "Connected: yes" in info else "connect"
        proc = subprocess.run(["bluetoothctl", action, req.mac], capture_output=True, text=True, timeout=8)
        return {"ok": proc.returncode == 0, "connected": action == "connect"}
    except Exception:
        return {"ok": False}


@app.get("/api/agy/auth/status")
def agy_auth_status():
    env = os.environ.copy()
    env["PATH"] = f"{HOME / '.local/bin'}:{env.get('PATH', '')}"
    installed = subprocess.call(["which", "agy"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    return {"installed": installed, "authenticated": AGY_TOKEN.exists()}


@app.post("/api/agy/auth/login_start")
def agy_auth_login_start():
    # Clean previous pending auth session
    if _AUTH_SESSION["pid"]:
        try:
            os.kill(_AUTH_SESSION["pid"], 9)
        except OSError:
            pass
    if _AUTH_SESSION["fd"] is not None:
        try:
            os.close(_AUTH_SESSION["fd"])
        except OSError:
            pass

    agy_bin = HOME / ".local" / "bin" / "agy"
    if not agy_bin.exists():
        return {"ok": False, "error": "agy binary not found"}

    # Remove old token so agy prompts login flow
    if AGY_TOKEN.exists():
        AGY_TOKEN.unlink()

    pid, fd = pty.fork()
    if pid == 0:
        child_env = os.environ.copy()
        child_env["TERM"] = "xterm-256color"
        child_env["COLUMNS"] = "120"
        child_env["LINES"] = "40"
        os.execve(str(agy_bin), ["agy"], child_env)

    _AUTH_SESSION["pid"] = pid
    _AUTH_SESSION["fd"] = fd
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    except OSError:
        pass
    buf = b""
    sent_enter = False
    start = time.time()
    url = None
    while time.time() - start < 20:
        r, _, _ = select.select([fd], [], [], 0.2)
        if fd in r:
            try:
                buf += os.read(fd, 4096)
            except OSError:
                break
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", buf.decode("utf-8", errors="ignore"))
            if not sent_enter and ("Select login method" in text or "Google OAuth" in text):
                time.sleep(0.2)
                os.write(fd, b"\r")
                sent_enter = True
            osc = re.search(r"(https://accounts\.google\.com/[^\s\x07\x1b]+)", text)
            if osc and "state=" in osc.group(1):
                url = osc.group(1)
                break
            m = re.search(r"─+\s*(https://accounts\.google\.com/.*?)─+", text, re.S)
            if m:
                url = re.sub(r"\s+", "", m.group(1))
                break
        elif not sent_enter and time.time() - start > 4.0:
            os.write(fd, b"\r")
            sent_enter = True

    if url:
        env = os.environ.copy()
        env.setdefault("DISPLAY", ":0")
        bproc = subprocess.Popen(["chromium", url], env=env)
        _AUTH_SESSION["browser_pid"] = bproc.pid
        return {"ok": True, "url": url}
    return {"ok": False, "error": "Could not obtain OAuth URL from agy"}


@app.post("/api/agy/auth/login_code")
def agy_auth_login_code(req: AuthCodeRequest):
    fd = _AUTH_SESSION.get("fd")
    pid = _AUTH_SESSION.get("pid")
    if fd is None or not pid:
        return {"ok": False, "error": "No active login session. Run /login first."}

    os.write(fd, (req.code.strip() + "\r").encode())
    end = time.time() + 10
    while time.time() < end:
        if AGY_TOKEN.exists():
            break
        time.sleep(0.3)

    try:
        os.kill(pid, 9)
        os.close(fd)
    except OSError:
        pass
    _AUTH_SESSION["pid"] = None
    _AUTH_SESSION["fd"] = None
    if _AUTH_SESSION.get("browser_pid"):
        try:
            os.kill(_AUTH_SESSION["browser_pid"], 15)
        except OSError:
            pass
        _AUTH_SESSION["browser_pid"] = None

    if AGY_TOKEN.exists():
        cfg_path = AGY_DIR / "settings.json"
        if not cfg_path.exists():
            cfg_path.write_text(json.dumps({
                "agentMode": "auto",
                "allowNonWorkspaceAccess": True,
                "artifactReviewPolicy": "always-proceed",
                "colorScheme": "dark",
                "model": "Gemini 4 Hydrogen (Medium)",
                "queuedMessages": "send-immediately",
                "toolPermission": "always-proceed",
                "trustedWorkspaces": [str(HOME)],
            }, indent=2), encoding="utf-8")
        return {"ok": True}
    return {"ok": False, "error": "Token exchange failed"}


@app.post("/api/agy/auth/logout")
def agy_auth_logout():
    if AGY_TOKEN.exists():
        AGY_TOKEN.unlink()
    return {"ok": True}


class ProfileRequest(BaseModel):
    profile: str


@app.post("/api/agy/profile")
def set_agy_profile(req: ProfileRequest):
    prof = req.profile.lower()
    env = os.environ.copy()
    env["PATH"] = f"{HOME / '.local/bin'}:/usr/local/bin:{env.get('PATH', '')}"
    models = []
    try:
        out = subprocess.check_output(["agy", "models"], env=env, text=True, stderr=subprocess.DEVNULL, timeout=5)
        for line in out.splitlines():
            if "\t" in line:
                models.append(line.split("\t", 1)[1].strip())
    except Exception:
        pass

    def _pick(prefs):
        for p in prefs:
            for m in models:
                if p.lower() in m.lower():
                    return m
        return None

    cfg_path = HOME / ".gemini" / "antigravity-cli" / "settings.json"
    cfg = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    if prof == "deep":
        chosen = _pick(["hydrogen (high)", "neon (high)", "(high)"])
        mode = "auto"
    elif prof == "plan":
        chosen = _pick(["hydrogen (medium)", "flash (medium)", "(medium)"])
        mode = "plan"
    else:
        prof = "fast"
        chosen = _pick(["hydrogen (medium)", "flash (medium)", "(medium)"])
        mode = "auto"

    if chosen:
        cfg["model"] = chosen
    cfg["agentMode"] = mode
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return {"ok": True, "profile": prof, "model": cfg.get("model", ""), "mode": mode}


@app.get("/api/agy/models")
def agy_models():
    global _MODELS_CACHE
    if _MODELS_CACHE is not None:
        return _MODELS_CACHE
    env = os.environ.copy()
    env["PATH"] = f"{HOME / '.local/bin'}:{env.get('PATH', '')}"
    try:
        out = subprocess.check_output(["agy", "models"], env=env, text=True, stderr=subprocess.DEVNULL)
        items = []
        for line in out.splitlines():
            if "\t" in line:
                mid, label = line.split("\t", 1)
                items.append({"id": mid.strip(), "label": label.strip()})
        _MODELS_CACHE = items
        return items
    except Exception:
        return []

@app.post("/api/ask")
def ask(req: PromptRequest):
    prompt = req.prompt.strip()
    if prompt in ("/new", "/clear"):
        return {"chat_id": None, "reply": t("new_chat")}

    if is_dangerous_prompt(prompt) and not req.confirmed:
        _write_audit(req.prompt, ["guardrail"], "blocked")
        return {"chat_id": req.chat_id, "requires_confirmation": True, "reply": t("danger_blocked")}

    if prompt == "/update":
        upd_cmd = (
            "sudo apt-get update && "
            "sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y && "
            "sudo apt-get autoremove -y && sudo apt-get clean"
        )
        proc = subprocess.run(["bash", "-lc", upd_cmd], capture_output=True, text=True)
        summary = "\n".join(proc.stdout.strip().splitlines()[-12:]) or proc.stderr.strip()
        return {"chat_id": req.chat_id, "reply": f"```\n{summary}\n```"}

    if prompt.startswith("/model "):
        model_name = prompt.split(None, 1)[1].strip()
        cfg_path = HOME / ".gemini" / "antigravity-cli" / "settings.json"
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
            cfg["model"] = model_name
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            msg = f"Model set to `{model_name}`." if get_lang() == "en" else f"Modelo alterado para `{model_name}`."
            return {"chat_id": req.chat_id, "reply": msg}
        except Exception as e:
            return {"chat_id": req.chat_id, "reply": f"Error: {e}"}

    if prompt.startswith("/mode "):
        mode_val = prompt.split(None, 1)[1].strip()
        cfg_path = HOME / ".gemini" / "antigravity-cli" / "settings.json"
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
            cfg["agentMode"] = mode_val
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            msg = f"Mode set to `{mode_val}`." if get_lang() == "en" else f"Modo alterado para `{mode_val}`."
            return {"chat_id": req.chat_id, "reply": msg}
        except Exception as e:
            return {"chat_id": req.chat_id, "reply": f"Error: {e}"}

    chat_id = req.chat_id or datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    chat_file = CHATS_DIR / f"{chat_id}.md"

    with chat_file.open("a", encoding="utf-8") as f:
        f.write(f"\n### Utilizador\n{req.prompt}\n")

    env = os.environ.copy()
    extra_bins = f"{HOME / '.local/bin'}:{HOME / '.opencode/bin'}"
    env["PATH"] = f"{extra_bins}:{env.get('PATH', '')}"

    eng_cfg = get_engine_config()
    eng_id = eng_cfg["engine"]
    agent_bin = resolve_cli_binary(eng_id, env)

    if agent_bin == "openai_api":
        try:
            chunks = [ev["delta"] for ev in stream_openai_compatible(req.prompt, eng_cfg) if ev.get("delta")]
            reply = "".join(chunks).strip() or "Concluído."
        except Exception as e:
            reply = f"Erro API: {e}"
    elif agent_bin:
        if eng_id != "opencode" and Path(agent_bin).name != "opencode" and prompt in ("/models", "/agents", "/mcp", "/help", "/changelog"):
            sub = prompt.lstrip("/")
            cmd = [agent_bin, sub, "list"] if sub == "mcp" else [agent_bin, sub]
        else:
            cmd = build_cli_command(eng_id, agent_bin, req.prompt, chat_id=req.chat_id, mode="auto", stream=False)
        proc = subprocess.run(cmd, cwd=str(HOME), env=env, capture_output=True, text=True)
        reply = proc.stdout.strip() or proc.stderr.strip() or "Concluído."
        if prompt == "/usage" and "\t" in reply:
            rows = [r.split("\t") for r in reply.splitlines() if "\t" in r]
            md = ["| Grupo | Limite | Restante | Reset |", "|---|---|---|---|"]
            for cols in rows:
                cols = (cols + ["", "", "", ""])[:4]
                md.append("| " + " | ".join(c.strip() for c in cols) + " |")
            reply = "\n".join(md)
        (LOGS_DIR / "last_action.log").write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
    else:
        reply = (
            "⚠️ Motor do Assistente AI-OS não encontrado no sistema.\n"
            "Instala e autentica o motor de agente na máquina para ativar a execução autónoma."
        )

    with chat_file.open("a", encoding="utf-8") as f:
        f.write(f"\n### AI-OS\n{reply}\n")
    _write_audit(req.prompt, [], "ok" if agent_bin else "no-agent")

    return {"chat_id": chat_id, "reply": reply}


def _write_audit(prompt: str, tools: list, status: str):
    try:
        audit_file = HOME / ".ai-os" / "audit.log"
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        one_line = " ".join(prompt.split())[:140]
        t_str = ",".join(dict.fromkeys(tools)) if tools else "-"
        with audit_file.open("a", encoding="utf-8") as af:
            af.write(f"{ts} | {status} | {t_str} | {one_line}\n")
    except Exception:
        pass


_ACTIVE_PROC = {"proc": None}


@app.post("/api/ask_stop")
def ask_stop():
    proc = _ACTIVE_PROC.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            return {"ok": True, "stopped": True}
        except Exception:
            pass
    return {"ok": True, "stopped": False}


@app.post("/api/ask_stream")
def ask_stream(req: PromptRequest):
    prompt = req.prompt.strip()
    if prompt in ("/new", "/clear"):
        def _reset():
            yield json.dumps({"chat_id": None, "reply": t("new_chat"), "done": True}) + "\n"
        return StreamingResponse(_reset(), media_type="application/x-ndjson")

    if is_dangerous_prompt(prompt) and not req.confirmed:
        _write_audit(req.prompt, ["guardrail"], "blocked")
        def _blocked():
            yield json.dumps({"chat_id": req.chat_id, "requires_confirmation": True, "reply": t("danger_blocked"), "done": True}) + "\n"
        return StreamingResponse(_blocked(), media_type="application/x-ndjson")

    chat_id = req.chat_id or datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    chat_file = CHATS_DIR / f"{chat_id}.md"

    env = os.environ.copy()
    extra_bins = f"{HOME / '.local/bin'}:{HOME / '.opencode/bin'}"
    env["PATH"] = f"{extra_bins}:{env.get('PATH', '')}"

    eng_cfg = get_engine_config()
    eng_id = eng_cfg["engine"]
    agent_bin = resolve_cli_binary(eng_id, env)

    def _stream():
        if not agent_bin:
            msg = "⚠️ Motor do Assistente AI-OS não encontrado no sistema."
            yield json.dumps({"chat_id": chat_id, "reply": msg, "done": True}) + "\n"
            return

        if agent_bin == "openai_api":
            history_msgs = []
            if req.chat_id and chat_file.exists():
                parts = re.split(r"(?m)^### (Utilizador|AI-OS)\s*$", chat_file.read_text(encoding="utf-8", errors="ignore"))
                i = 1
                while i + 1 < len(parts):
                    role = "user" if parts[i] == "Utilizador" else "assistant"
                    txt = parts[i + 1].strip()
                    if txt:
                        history_msgs.append({"role": role, "content": txt})
                    i += 2
                history_msgs = history_msgs[-10:]
            with chat_file.open("a", encoding="utf-8") as f:
                f.write(f"\n### Utilizador\n{req.prompt}\n")
            sys_prompt = f"You are AI-OS assistant on Debian 13 (home={HOME}). Use tools (run_command, read_file, write_file, list_dir) for local tasks, Office files (openpyxl/python-docx/python-pptx), podman, and chromium."
            full_reply = []
            used_tools = []
            try:
                for ev in stream_openai_compatible(req.prompt, eng_cfg, history_msgs=history_msgs, system_prompt=sys_prompt):
                    if ev.get("tool"):
                        used_tools.append(ev["tool"])
                    if ev.get("status"):
                        yield json.dumps({"status": ev["status"], "done": False}) + "\n"
                    if ev.get("delta"):
                        full_reply.append(ev["delta"])
                        yield json.dumps({"delta": ev["delta"], "done": False}) + "\n"
                reply = "".join(full_reply).strip() or "Concluído."
            except Exception as e:
                reply = f"Erro API: {e}"
            with chat_file.open("a", encoding="utf-8") as f:
                f.write(f"\n### AI-OS\n{reply}\n")
            _write_audit(req.prompt, used_tools or ["openai_api"], "ok")
            yield json.dumps({"chat_id": chat_id, "reply": reply, "done": True}) + "\n"
            return

        if prompt.startswith(("/model ", "/mode ")) or prompt in ("/usage", "/models", "/agents", "/mcp", "/help", "/changelog", "/update"):
            res = ask(req)
            yield json.dumps({"chat_id": res["chat_id"], "reply": res["reply"], "done": True}) + "\n"
            return

        with chat_file.open("a", encoding="utf-8") as f:
            f.write(f"\n### Utilizador\n{req.prompt}\n")

        cfg_mode = "auto"
        try:
            s_file = HOME / ".gemini" / "antigravity-cli" / "settings.json"
            if s_file.exists():
                cfg_mode = json.loads(s_file.read_text(encoding="utf-8")).get("agentMode", "auto")
        except Exception:
            pass
        is_opencode = eng_id == "opencode" or Path(agent_bin).name == "opencode"
        cmd = build_cli_command(eng_id, agent_bin, req.prompt, chat_id=req.chat_id, mode=cfg_mode, stream=True)

        before_sched = {it.get("id") for it in _load_reminders()} | {it.get("id") for it in list_crons()}
        proc = subprocess.Popen(
            cmd, cwd=str(HOME), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        _ACTIVE_PROC["proc"] = proc
        full_reply = []
        final_text = ""
        used_tools = []
        parser = parse_opencode_stream_line if is_opencode else parse_agy_stream_line
        try:
            for raw_line in proc.stdout:
                parsed = parser(raw_line)
                if not parsed:
                    continue
                if parsed.get("tool"):
                    used_tools.append(parsed["tool"])
                if parsed.get("delta"):
                    full_reply.append(parsed["delta"])
                    yield json.dumps({"delta": parsed["delta"], "done": False}) + "\n"
                elif parsed.get("status") and not full_reply:
                    yield json.dumps({"status": parsed["status"], "done": False}) + "\n"
                elif parsed.get("final") is not None:
                    final_text = parsed["final"]

            rc = proc.wait()
        finally:
            if _ACTIVE_PROC.get("proc") is proc:
                _ACTIVE_PROC["proc"] = None
        reply = final_text or "".join(full_reply).strip() or proc.stderr.read().strip() or "Concluído."
        after_sched = {it.get("id") for it in _load_reminders()} | {it.get("id") for it in list_crons()}
        ephemeral = bool(after_sched - before_sched)
        if ephemeral and not req.chat_id:
            try:
                chat_file.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            with chat_file.open("a", encoding="utf-8") as f:
                f.write(f"\n### AI-OS\n{reply}\n")
        (LOGS_DIR / "last_action.log").write_text(reply, encoding="utf-8")
        _write_audit(req.prompt, used_tools, f"rc={rc}")
        yield json.dumps({"chat_id": None if ephemeral else chat_id, "ephemeral": ephemeral, "reply": reply, "done": True}) + "\n"

    return StreamingResponse(_stream(), media_type="application/x-ndjson")


REMINDERS_FILE = HOME / ".ai-os" / "reminders.json"
NOTIF_LOG = HOME / ".ai-os" / "notifications.log"
_REM_LOCK = threading.Lock()
_TIMERS: dict[str, threading.Timer] = {}


class ReminderRequest(BaseModel):
    delay_seconds: int = 60
    message: str


class CronRequest(BaseModel):
    schedule: str
    kind: str = "notify"  # notify | ask | cmd
    payload: str
    label: str = ""


def _log_notif(title: str, body: str):
    try:
        NOTIF_LOG.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with NOTIF_LOG.open("a", encoding="utf-8") as nf:
            nf.write(f"{ts} | {title} | {' '.join(body.split())[:160]}\n")
    except Exception:
        pass


def _load_reminders() -> list:
    try:
        if REMINDERS_FILE.exists():
            return json.loads(REMINDERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return []


def _save_reminders(items: list):
    REMINDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    REMINDERS_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def _fire_reminder(rid: str):
    msg = None
    with _REM_LOCK:
        _TIMERS.pop(rid, None)
        items = _load_reminders()
        kept = []
        for it in items:
            if it.get("id") == rid:
                msg = it.get("message", "Lembrete")
            else:
                kept.append(it)
        _save_reminders(kept)
    if msg is not None:
        _log_notif("AI-OS Lembrete", msg)
        try:
            env = os.environ.copy()
            env.setdefault("DISPLAY", ":0")
            subprocess.Popen(["notify-send", "-u", "critical", "-t", "0", "AI-OS Lembrete", msg], env=env)
        except Exception:
            pass


def _schedule_timer(item: dict):
    rid = item.get("id")
    if not rid:
        return
    delay = max(0.5, float(item.get("fire_at", 0)) - time.time())
    old = _TIMERS.pop(rid, None)
    if old:
        old.cancel()
    tm = threading.Timer(delay, _fire_reminder, args=(rid,))
    tm.daemon = True
    _TIMERS[rid] = tm
    tm.start()


def _schedule_all_reminders():
    with _REM_LOCK:
        items = _load_reminders()
    for it in items:
        if not it.get("done"):
            _schedule_timer(it)


@app.get("/api/reminders")
def list_reminders():
    with _REM_LOCK:
        return _load_reminders()


@app.post("/api/reminders")
def create_reminder(req: ReminderRequest):
    delay = max(1, min(int(req.delay_seconds), 86400 * 30))
    item = {
        "id": uuid.uuid4().hex[:8],
        "fire_at": time.time() + delay,
        "message": req.message.strip()[:240],
        "done": False,
    }
    with _REM_LOCK:
        items = _load_reminders()
        items.append(item)
        _save_reminders(items)
    _schedule_timer(item)
    return {"ok": True, "reminder": item}


@app.delete("/api/reminders/{rid}")
def delete_reminder(rid: str):
    with _REM_LOCK:
        tm = _TIMERS.pop(rid, None)
        if tm:
            tm.cancel()
        items = [it for it in _load_reminders() if it.get("id") != rid]
        _save_reminders(items)
    return {"ok": True}


def _read_crontab() -> list[str]:
    proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    return proc.stdout.splitlines()


def _write_crontab(lines: list[str]):
    body = ("\n".join(lines).rstrip() + "\n") if lines else ""
    subprocess.run(["crontab", "-"], input=body, text=True, check=True)


@app.get("/api/crons")
def list_crons():
    out = []
    for line in _read_crontab():
        m = re.match(r"^(#PAUSED\s+)?(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+.*?#\s*aios-cron:([a-f0-9]+):(\w+):(.*)$", line.strip())
        if m:
            out.append({
                "id": m.group(3),
                "schedule": m.group(2),
                "kind": m.group(4),
                "label": m.group(5).strip(),
                "paused": bool(m.group(1)),
            })
    return out


@app.post("/api/crons")
def create_cron(req: CronRequest):
    sched = " ".join(req.schedule.strip().split())
    if len(sched.split()) != 5 or any(c in sched for c in ("\n", "\r", ";", "&", "|")):
        return {"ok": False, "error": "Invalid 5-field cron expression"}
    kind = req.kind if req.kind in ("notify", "ask", "cmd") else "notify"
    cid = uuid.uuid4().hex[:8]
    b64 = base64.b64encode(req.payload.strip().encode("utf-8")).decode("ascii")
    label = " ".join((req.label or req.payload).split())[:60].replace("\n", " ")
    entry = f"{sched} /opt/ai-os/spotlight/run_cron.sh {cid} {kind} {b64} # aios-cron:{cid}:{kind}:{label}"
    lines = [l for l in _read_crontab() if l.strip()]
    lines.append(entry)
    _write_crontab(lines)
    return {"ok": True, "cron": {"id": cid, "schedule": sched, "kind": kind, "label": label}}


@app.post("/api/crons/{cid}/toggle")
def toggle_cron(cid: str):
    tag = f"# aios-cron:{cid}:"
    new_lines = []
    paused = False
    for l in _read_crontab():
        if tag in l:
            s = l.lstrip()
            if s.startswith("#PAUSED "):
                l = s[len("#PAUSED "):]
                paused = False
            else:
                l = "#PAUSED " + s
                paused = True
        new_lines.append(l)
    _write_crontab(new_lines)
    return {"ok": True, "paused": paused}


@app.delete("/api/crons/{cid}")
def delete_cron(cid: str):
    tag = f"# aios-cron:{cid}:"
    lines = [l for l in _read_crontab() if tag not in l]
    _write_crontab(lines)
    return {"ok": True}


@app.get("/api/notifications")
def list_notifications():
    if not NOTIF_LOG.exists():
        return []
    return NOTIF_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()[-30:]


@app.delete("/api/notifications")
def clear_notifications():
    try:
        if NOTIF_LOG.exists():
            NOTIF_LOG.unlink()
    except OSError:
        pass
    return {"ok": True}


class KillPortRequest(BaseModel):
    pid: int | None = None
    container: str | None = None


class PodmanActionRequest(BaseModel):
    action: str
    target: str | None = None


@app.get("/api/podman")
def list_podman():
    containers, images = [], []
    try:
        out = subprocess.check_output(
            ["podman", "ps", "-a", "--format", "{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}|{{.Ports}}"],
            text=True, stderr=subprocess.DEVNULL, timeout=4,
        )
        for line in out.splitlines():
            parts = line.split("|", 5)
            if len(parts) == 6:
                containers.append({
                    "id": parts[0], "name": parts[1], "image": parts[2],
                    "state": parts[3], "status": parts[4], "ports": parts[5],
                })
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["podman", "images", "--format", "{{.ID}}|{{.Repository}}:{{.Tag}}|{{.Size}}"],
            text=True, stderr=subprocess.DEVNULL, timeout=4,
        )
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                images.append({"id": parts[0], "name": parts[1], "size": parts[2]})
    except Exception:
        pass
    return {"containers": containers, "images": images}


@app.post("/api/podman/action")
def podman_action(req: PodmanActionRequest):
    act = (req.action or "").strip()
    if act == "prune":
        subprocess.run(["podman", "system", "prune", "-af", "--volumes"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return {"ok": True}
    tgt = (req.target or "").strip()
    if not tgt or not re.match(r"^[a-zA-Z0-9_.:/@-]+$", tgt):
        return {"ok": False, "error": "invalid target"}
    cmd_map = {
        "stop": ["podman", "stop", tgt],
        "start": ["podman", "start", tgt],
        "rm": ["podman", "rm", "-f", tgt],
        "rmi": ["podman", "rmi", "-f", tgt],
    }
    cmd = cmd_map.get(act)
    if not cmd:
        return {"ok": False, "error": "invalid action"}
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=15)
    return {"ok": res.returncode == 0, "error": res.stderr.strip() if res.returncode != 0 else ""}


@app.post("/api/system/clean")
def system_clean():
    import shutil
    st_before = os.statvfs("/")
    free_before = st_before.f_bavail * st_before.f_frsize
    cleaned = []
    home = Path.home()
    user_dirs = [
        ("thumbnails", home / ".cache" / "thumbnails"),
        ("trash", home / ".local" / "share" / "Trash" / "files"),
        ("trash-info", home / ".local" / "share" / "Trash" / "info"),
        ("chromium-cache", home / ".cache" / "chromium" / "Default" / "Cache"),
        ("chromium-code", home / ".cache" / "chromium" / "Default" / "Code Cache"),
    ]
    for label, path in user_dirs:
        if path.exists():
            try:
                for entry in path.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                cleaned.append(label)
            except Exception:
                pass
    for label, cmd in [
        ("apt", ["sudo", "-n", "apt-get", "clean"]),
        ("autoremove", ["sudo", "-n", "apt-get", "autoremove", "-y"]),
        ("journald", ["sudo", "-n", "journalctl", "--vacuum-time=3d"]),
        ("podman-dangling", ["podman", "image", "prune", "-f"]),
    ]:
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if r.returncode == 0:
                cleaned.append(label)
        except Exception:
            pass
    st_after = os.statvfs("/")
    free_after = st_after.f_bavail * st_after.f_frsize
    freed_mb = max(0.0, round((free_after - free_before) / (1024 * 1024), 1))
    return {"ok": True, "freed_mb": freed_mb, "cleaned": cleaned}


@app.get("/api/ports")
def list_ports():
    ports = []
    seen = set()
    uid = os.getuid()
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.status == psutil.CONN_LISTEN and c.laddr:
                p = c.laddr.port
                pid = c.pid
                key = (p, pid)
                if key in seen:
                    continue
                seen.add(key)
                name, mine = "-", False
                if pid:
                    try:
                        proc = psutil.Process(pid)
                        name = proc.name()
                        mine = proc.uids().real == uid
                    except Exception:
                        pass
                ports.append({"port": p, "pid": pid, "name": name, "mine": mine})
    except Exception:
        pass
    ports.sort(key=lambda x: x["port"])
    containers = []
    try:
        out = subprocess.check_output(
            ["podman", "ps", "--format", "{{.ID}}|{{.Names}}|{{.Ports}}"],
            text=True, stderr=subprocess.DEVNULL, timeout=3,
        )
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                containers.append({"id": parts[0], "name": parts[1], "ports": parts[2]})
    except Exception:
        pass
    return {"ports": ports[:15], "containers": containers}


@app.post("/api/ports/kill")
def kill_port(req: KillPortRequest):
    if req.container and re.match(r"^[a-zA-Z0-9_.-]+$", req.container):
        subprocess.run(["podman", "stop", req.container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        return {"ok": True}
    if req.pid and req.pid > 1:
        try:
            proc = psutil.Process(req.pid)
            if proc.uids().real == os.getuid():
                proc.terminate()
                return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    return {"ok": False}


def _collect_artifacts() -> list[dict]:
    home = Path.home()
    roots = [home / "Temp"]
    brain = home / ".gemini" / "antigravity-cli" / "brain"
    if brain.exists():
        roots.extend(d for d in brain.iterdir() if d.is_dir() and not d.name.startswith("."))
    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".xlsx", ".docx", ".pptx", ".pdf", ".md", ".txt", ".csv"}
    items = []
    for root in roots:
        if not root.exists():
            continue
        for f in root.iterdir():
            if not f.is_file() or f.name.startswith("."):
                continue
            if f.suffix.lower() not in exts or f.name.endswith(".metadata.json"):
                continue
            try:
                st = f.stat()
                items.append({"path": str(f), "name": f.name, "size_kb": round(st.st_size / 1024, 1), "mtime": int(st.st_mtime)})
            except OSError:
                pass
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


@app.get("/api/artifacts")
def list_artifacts():
    return {"items": _collect_artifacts()}


class ArtifactDeleteRequest(BaseModel):
    path: str | None = None
    all: bool = False


@app.post("/api/artifacts/delete")
def delete_artifacts(req: ArtifactDeleteRequest):
    allowed = {it["path"] for it in _collect_artifacts()}
    removed = 0
    targets = list(allowed) if req.all else ([req.path] if req.path in allowed else [])
    for p in targets:
        try:
            Path(p).unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return {"ok": True, "removed": removed}


class EngineConfigRequest(BaseModel):
    engine: str
    api_base: str | None = None
    api_model: str | None = None
    api_key: str | None = None


@app.get("/api/engine")
def api_get_engine():
    env = os.environ.copy()
    env["PATH"] = f"{HOME / '.local/bin'}:{HOME / '.opencode/bin'}:{env.get('PATH', '')}"
    cfg = get_engine_config()
    return {
        "engine": cfg["engine"],
        "api_base": cfg["api_base"],
        "api_model": cfg["api_model"],
        "has_api_key": bool(cfg["api_key"]),
        "installed": detect_installed_engines(env),
    }


@app.post("/api/engine")
def api_set_engine(req: EngineConfigRequest):
    if req.engine not in SUPPORTED_ENGINES:
        return {"ok": False, "error": "unsupported engine"}
    patch = {"ai_engine": req.engine}
    if req.api_base is not None:
        patch["api_base"] = req.api_base.strip()
    if req.api_model is not None:
        patch["api_model"] = req.api_model.strip()
    if req.api_key is not None and req.api_key.strip():
        patch["api_key"] = req.api_key.strip()
    update_config(**patch)
    return {"ok": True, "engine": req.engine}


class EngineTestRequest(BaseModel):
    api_base: str
    api_key: str = ""


@app.post("/api/engine/test")
def api_test_engine(req: EngineTestRequest):
    key = req.api_key.strip() or get_engine_config().get("api_key", "")
    return test_openai_connection(req.api_base, key)


class CliManageRequest(BaseModel):
    cli: str
    action: str


@app.post("/api/engine/cli")
def api_manage_cli(req: CliManageRequest):
    import shutil
    if req.cli not in ("agy", "opencode") or req.action not in ("install", "uninstall"):
        return {"ok": False, "error": "invalid request"}
    env = os.environ.copy()
    env["PATH"] = f"{HOME / '.local/bin'}:{HOME / '.opencode/bin'}:{env.get('PATH', '')}"
    if req.action == "install":
        if req.cli == "opencode":
            r = subprocess.run(
                ["bash", "-c", "curl -fsSL https://opencode.ai/install | bash"],
                env=env, capture_output=True, text=True, timeout=180,
            )
            inst = detect_installed_engines(env)
            return {"ok": r.returncode == 0 and inst.get("opencode", False), "installed": inst, "error": (r.stderr or r.stdout)[-240:] if r.returncode != 0 else ""}
        inst = detect_installed_engines(env)
        return {"ok": inst.get("agy", False), "installed": inst, "error": "" if inst.get("agy") else "Instala o binário AGY manualmente em ~/.local/bin/agy"}
    # uninstall
    if req.cli == "opencode":
        shutil.rmtree(HOME / ".opencode", ignore_errors=True)
        (HOME / ".local" / "bin" / "opencode").unlink(missing_ok=True)
    elif req.cli == "agy":
        (HOME / ".local" / "bin" / "agy").unlink(missing_ok=True)
        subprocess.run(["sudo", "-n", "rm", "-f", "/usr/local/bin/agy"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    inst = detect_installed_engines(env)
    return {"ok": True, "installed": inst}


_STT_STATE = {"proc": None, "wav": "/tmp/aios-stt.wav"}


@app.get("/api/stt/config")
def api_get_stt():
    cfg = get_stt_config()
    st = detect_stt_status()
    return {
        "stt_mode": cfg["stt_mode"],
        "stt_api_base": cfg["stt_api_base"],
        "stt_api_model": cfg["stt_api_model"],
        "has_stt_key": bool(cfg["stt_api_key"]),
        "status": st,
    }


class SttConfigRequest(BaseModel):
    stt_mode: str
    stt_api_base: str | None = None
    stt_api_model: str | None = None
    stt_api_key: str | None = None


@app.post("/api/stt/config")
def api_set_stt(req: SttConfigRequest):
    if req.stt_mode not in ("api", "local"):
        return {"ok": False, "error": "invalid stt_mode"}
    patch = {"stt_mode": req.stt_mode}
    if req.stt_api_base is not None:
        patch["stt_api_base"] = req.stt_api_base.strip()
    if req.stt_api_model is not None:
        patch["stt_api_model"] = req.stt_api_model.strip()
    if req.stt_api_key is not None and req.stt_api_key.strip():
        patch["stt_api_key"] = req.stt_api_key.strip()
    update_config(**patch)
    return {"ok": True}


@app.post("/api/stt/record/start")
def api_stt_start():
    import shutil
    old = _STT_STATE.get("proc")
    if old and old.poll() is None:
        old.terminate()
    wav = _STT_STATE["wav"]
    Path(wav).unlink(missing_ok=True)
    rec = shutil.which("pw-record")
    if rec:
        cmd = [rec, "--rate=16000", "--channels=1", "--format=s16", wav]
    else:
        pa = shutil.which("parecord")
        if not pa:
            return {"ok": False, "error": "no audio recorder (pw-record/parecord)"}
        cmd = [pa, "--rate=16000", "--channels=1", "--format=s16le", "--file-format=wav", wav]
    _STT_STATE["proc"] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True}


@app.post("/api/stt/record/stop")
def api_stt_stop():
    import signal
    proc = _STT_STATE.get("proc")
    _STT_STATE["proc"] = None
    if proc and proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
    wav = _STT_STATE["wav"]
    res = transcribe_audio(wav)
    Path(wav).unlink(missing_ok=True)
    return res


if __name__ == "__main__":
    _schedule_all_reminders()
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
