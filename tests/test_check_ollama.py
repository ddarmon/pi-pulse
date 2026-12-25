"""Exercise the shared Ollama check without calling a model or starting Ollama."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sources"))

import check_ollama as check

BASE = "https://gateway.example/prefix/v1"


def reply(body: bytes, status: int = 200, code: int = 0):
    return subprocess.CompletedProcess([], code, stdout=body + b"\n" + str(status).encode())


class ReadinessTests(unittest.TestCase):
    def test_recovery_uses_configured_path_and_logs_only_diagnostics(self):
        replies = [reply(b"internal detail", 503), reply(b"unused", 0, 7),
                   reply(b'{"object":"list","data":[]}')]
        with patch.object(check.subprocess, "run", side_effect=replies) as run, \
                patch.object(check.time, "sleep"), contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertTrue(check.wait_for_ollama(BASE + "/", "brief"))
        self.assertEqual(run.call_count, 3)
        for args, kwargs in run.call_args_list:
            command = args[0]
            self.assertEqual(command[-1], BASE + "/models")
            self.assertNotIn("--location", command)
            self.assertLessEqual(kwargs["timeout"], 3)
        for detail in ["HTTP 503", "connection failed", "attempt 3", "model list ready"]:
            self.assertIn(detail, log.getvalue())
        self.assertNotIn("internal detail", log.getvalue())
        self.assertNotIn("gateway.example", log.getvalue())

    def test_wrong_service_or_bad_response_is_not_ready(self):
        for response in [reply(b'{"data":[]}', 302), reply(b"login page"),
                         reply(b'{"error":"no access"}'), reply(b'{"data":{}}')]:
            with self.subTest(response=response), patch.object(check.subprocess, "run", return_value=response):
                self.assertFalse(check.probe(BASE + "/models", 1)[0])

    def test_deadline_includes_time_spent_connecting(self):
        with patch.object(check.time, "monotonic", side_effect=[0, 0, 1.5, 2.5, 3, 3]), \
                patch.object(check.time, "sleep") as sleep, \
                patch.object(check.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 1)) as run, \
                contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertFalse(check.wait_for_ollama(BASE, "brief", 3))
        self.assertEqual([kw["timeout"] for _, kw in run.call_args_list], [3, 0.5])
        self.assertLessEqual(sum(args[0] for args, _ in sleep.call_args_list), 1)
        self.assertIn("request timed out", log.getvalue())
        self.assertIn("unavailable after 3s", log.getvalue())

    def test_invalid_endpoint_fails_before_network(self):
        for url in ["file:///invalid", "https://user:pw@example.org/v1", BASE + "?key=value"]:
            with self.assertRaises(ValueError), patch.object(check.subprocess, "run") as run:
                check.wait_for_ollama(url, "suggest")
            run.assert_not_called()

    def test_runner_checks_only_stages_that_use_ollama(self):
        # Exercise the real shell function and CLI against a stub curl.
        runner = (ROOT / "pulse.sh").read_text()
        start = runner.index("check_ollama() {")
        helper = runner[start:runner.index("\n}", start) + 2]
        self.assertNotIn("ollama serve", runner)
        self.assertIn('check_ollama lede "$LEDE_PROVIDER"', runner)
        self.assertIn('check_ollama suggest "$SUGGEST_PROVIDER"', runner)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sources").symlink_to(ROOT / "sources")
            (root / "models.json").write_text(json.dumps({"providers": {"ollama": {"baseUrl": BASE}}}))
            stub = root / "curl"
            stub.write_text("#!/bin/bash\nprintf '%s\\n' \"${!#}\" >>urls\n"
                            "printf '%s\\n200' '{\"data\":[]}'\n")
            stub.chmod(0o700)
            script = helper + r'''
set -eu
LOG_DIR=.
PI_AGENT_DIR=.
log() { echo "$*"; }
check_ollama brief other other
test ! -e ollama.log
check_ollama brief other ollama ollama
check_ollama suggest ollama
'''
            subprocess.run(["/bin/bash", "-c", script], cwd=root, capture_output=True, check=True,
                           env=dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"]), timeout=5)
            self.assertEqual((root / "urls").read_text().splitlines(), [BASE + "/models"] * 2)
            lines = (root / "ollama.log").read_text().splitlines()
            self.assertEqual([line.split()[0] for line in lines], ["brief", "suggest"])
