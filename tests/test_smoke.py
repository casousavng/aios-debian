#!/usr/bin/env python3
"""Smoke test suite for AI-OS Spotlight, Server API, i18n, and configs."""
import py_compile
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTLIGHT = ROOT / "spotlight"
sys.path.insert(0, str(SPOTLIGHT))

import i18n  # noqa: E402
import engines  # noqa: E402
import stt  # noqa: E402


class SmokeTests(unittest.TestCase):
    def test_python_compiles(self):
        for py in sorted(SPOTLIGHT.glob("*.py")):
            py_compile.compile(str(py), doraise=True)

    def test_shell_syntax(self):
        for sh in list(SPOTLIGHT.glob("*.sh")) + [ROOT / "install-aios.sh", ROOT / "build-iso.sh"]:
            res = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{sh}: {res.stderr}")

    def test_openbox_rc_xml_valid(self):
        ET.parse(ROOT / "config" / "openbox" / "rc.xml")

    def test_i18n_keys_parity(self):
        pt_keys = set(i18n.STRINGS["pt"].keys())
        en_keys = set(i18n.STRINGS["en"].keys())
        self.assertEqual(pt_keys, en_keys)

    def test_dangerous_prompt_guardrail(self):
        self.assertEqual(i18n.is_dangerous_prompt("rm -rf /tmp/foo"), "destructive_delete")
        self.assertEqual(i18n.is_dangerous_prompt("sudo apt remove firefox"), "pkg_remove")
        self.assertEqual(i18n.is_dangerous_prompt("mkfs.ext4 /dev/sda1"), "disk_format")
        self.assertEqual(i18n.is_dangerous_prompt("reiniciar o sistema"), "power_action")
        self.assertIsNone(i18n.is_dangerous_prompt("lista ficheiros em ~/Downloads"))
        self.assertIsNone(i18n.is_dangerous_prompt("/new"))

    def test_human_cron(self):
        self.assertEqual(i18n.human_cron("0 9 * * *", "pt"), "Todos os dias às 09:00")
        self.assertEqual(i18n.human_cron("*/5 * * * *", "pt"), "A cada 5 min")
        self.assertEqual(i18n.human_cron("30 14 * * 1-5", "en"), "Weekdays at 14:30")

    def test_engine_defaults_to_agy(self):
        cfg = engines.get_engine_config()
        self.assertIn(cfg["engine"], engines.SUPPORTED_ENGINES)
        self.assertEqual(engines.SUPPORTED_ENGINES[0], "agy")

    def test_agy_cli_command_unchanged(self):
        cmd_stream = engines.build_cli_command("agy", "/usr/local/bin/agy", "ola", chat_id="c1", mode="auto", stream=True)
        self.assertEqual(
            cmd_stream,
            ["/usr/local/bin/agy", "--mode", "auto", "--dangerously-skip-permissions", "--output-format", "stream-json", "--continue", "-p", "ola"],
        )
        cmd_usage = engines.build_cli_command("agy", "/usr/local/bin/agy", "/usage", chat_id="c1", mode="auto", stream=False)
        self.assertNotIn("--continue", cmd_usage)
        self.assertEqual(cmd_usage, ["/usr/local/bin/agy", "--mode", "auto", "--dangerously-skip-permissions", "-p", "/usage"])

    def test_opencode_cli_command(self):
        cmd = engines.build_cli_command("opencode", "/usr/bin/opencode", "gera X", stream=True)
        self.assertEqual(cmd, ["/usr/bin/opencode", "run", "--format", "json", "gera X"])

    def test_stream_parsers(self):
        agy_ev = '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Olá"}}'
        self.assertEqual(engines.parse_agy_stream_line(agy_ev), {"delta": "Olá", "tool": None})
        agy_tool = '{"event":"step_update","step_update":{"step_type":"tool_call","tool_name":"run_command"}}'
        self.assertEqual(engines.parse_agy_stream_line(agy_tool), {"status": "run_command", "tool": "run_command"})
        oc_ev = '{"type":"text","part":{"text":"Mundo"}}'
        self.assertEqual(engines.parse_opencode_stream_line(oc_ev), {"delta": "Mundo"})
        self.assertEqual(engines.parse_openai_sse_line('data: {"choices":[{"delta":{"content":"Hi"}}]}'), {"content": "Hi"})
        self.assertIsNone(engines.parse_openai_sse_line("data: [DONE]"))

    def test_api_presets_and_tools(self):
        self.assertIn("groq", engines.API_PRESETS)
        self.assertEqual(len(engines.TOOL_SCHEMAS), 4)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fp = f"{td}/hello.txt"
            self.assertIn("OK:", engines.execute_tool("write_file", {"path": fp, "content": "abc"}))
            self.assertEqual(engines.execute_tool("read_file", {"path": fp}), "abc")
            self.assertIn("hello.txt", engines.execute_tool("list_dir", {"path": td}))
            self.assertEqual(engines.execute_tool("run_command", {"command": "echo tool_ok"}), "tool_ok")

    def test_stt_defaults_and_multipart(self):
        cfg = stt.get_stt_config()
        self.assertIn(cfg["stt_mode"], ("api", "local"))
        self.assertEqual(cfg["stt_api_model"], stt.DEFAULT_STT_MODEL)
        body, ctype = stt.build_multipart_whisper(b"RIFFtest", "voice.wav", "whisper-large-v3-turbo", "pt")
        self.assertIn("multipart/form-data; boundary=", ctype)
        self.assertIn(b'name="model"', body)
        self.assertIn(b'filename="voice.wav"', body)


if __name__ == "__main__":
    unittest.main()
