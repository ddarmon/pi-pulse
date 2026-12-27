"""Offline checks for deadlines, missing signals and post-delivery reporting."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sources"))
import check_feedback
import collect_anki
import ingest_feedback
import scout_feedback
import review_feedback
import feedback_server


class Operations(unittest.TestCase):
    def test_deadline_and_nonzero_exit(self):
        for source, code in [("import time; time.sleep(15)", 124), ("raise SystemExit(3)", 3)]:
            result = subprocess.run(
                [sys.executable, str(ROOT / "sources/run_bounded.py"), "1",
                 sys.executable, "-c", source], timeout=7, capture_output=True,
            )
            self.assertEqual(result.returncode, code)

    def test_partial_output_cannot_pass_retry(self):
        retry = (ROOT / "pulse.sh").read_text().split("run_pi_retry() {", 1)[1].split("\n}", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "sources").mkdir()
            (path / "sources/log_capability.py").touch()
            (path / "sources/run_bounded.py").symlink_to(ROOT / "sources/run_bounded.py")
            script = "run_pi_retry() {" + retry + """
}
SYNTH_RETRIES=1
STAGE_TIMEOUT=4
log() { echo "$*"; }
run_pi_retry out err test -- bash -c 'echo partial; echo ECONNREFUSED >&2; exit 1'
"""
            result = subprocess.run(["/bin/bash", "-c", script], cwd=tmp, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual((path / "out").read_text(), "")
            self.assertIn("connection refused", result.stdout)
            self.assertIn("ECONNREFUSED", (path / "err.attempt-1").read_text())

    def test_silent_provider_errors_are_reported(self):
        retry = (ROOT / "pulse.sh").read_text().split("run_pi_retry() {", 1)[1].split("\n}", 1)[0]
        for message, attempts in (("413 body too large", 1), ("503 overloaded", 2)):
            with self.subTest(message), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)
                (path / "sources").mkdir()
                (path / "sources/log_capability.py").touch()
                for name in ("run_bounded.py", "session_error.py"):
                    (path / "sources" / name).symlink_to(ROOT / "sources" / name)
                (path / "sessions").mkdir()
                record = json.dumps({"type": "message", "message": {
                    "role": "assistant", "content": [], "stopReason": "error", "errorMessage": message}})
                (path / "record").write_text(record + "\n")
                script = "run_pi_retry() {" + retry + """
}
SYNTH_RETRIES=2
STAGE_TIMEOUT=4
sleep() { :; }
log() { echo "$*"; }
run_pi_retry out err test -- bash -c 'cp record sessions/s.jsonl' pi --session-dir sessions @input
"""
                result = subprocess.run(["/bin/bash", "-euc", script], cwd=tmp, text=True, capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"provider error ({message})", result.stdout)
                self.assertIn(message, (path / "err.attempt-1").read_text())
                self.assertEqual(len(list(path.glob("err.attempt-*"))), attempts)

    def test_anki_errors_and_empty_success(self):
        with contextlib.redirect_stderr(io.StringIO()), patch.object(subprocess, "check_output") as ask:
            for reply in ("{}", "[]", "broken", '{"error":"no"}'):
                ask.return_value = reply
                self.assertIsNone(collect_anki.query(Path("fake"), "test", 3))
            ask.return_value = '{"notes":[]}'
            self.assertEqual(collect_anki.query(Path("fake"), "test", 3), {"notes": []})
            ask.side_effect = subprocess.TimeoutExpired("fake", 30)
            self.assertIsNone(collect_anki.query(Path("fake"), "test", 3))

    def test_feedback_probe_requires_expected_brief(self):
        with patch("check_feedback.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'<a href="/brief/2026-01-01-0500">'
            self.assertTrue(check_feedback.check("127.0.0.1", 1234, "2026-01-01-0500"))
            self.assertFalse(check_feedback.check("127.0.0.1", 1234, "2026-01-02-0500"))
            with self.assertRaises(ValueError):
                check_feedback.check("example.org", 1234, "2026-01-02-0500")
            self.assertEqual(connect.call_count, 2)

    def test_delivery_after_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "manifest.tsv").write_text("01\ttracked\thttps://example.org/a\n03\tbridge\thttps://example.org/b\n")
            (path / "03").mkdir()
            (path / "03/body.md").write_text("## Example (bridge)\n")
            (path / "03/slot.md").write_text("## Card 3 (bridge)\n- **Signal:** S7\n")
            scout_feedback.record_delivery(path, path / "delivered.json")
            record = json.loads((path / "delivered.json").read_text())
            self.assertEqual(record["cards"], [{"card": 1, "slot": "03", "signal": "S7"}])

    def test_pilot_expires_after_thirty_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for n, day in enumerate(["2026-01-01", "2026-01-30", "2026-01-31"]):
                log = root / day / "scout-feedback.json"
                log.parent.mkdir()
                with patch.object(sys, "argv", ["pilot", "seed", day, str(log),
                                             "--ledger", str(root / "empty")]), \
                     patch.dict("os.environ", {"PI_PULSE_SCOUT_FEEDBACK": "pilot"}), \
                     contextlib.redirect_stdout(io.StringIO()):
                    scout_feedback.main()
                record = json.loads(log.read_text())
                self.assertEqual(record["mode"], "pilot" if n < 2 else "off")
                self.assertEqual(record["pilot_start"], "2026-01-01")

    def test_interleaved_terminal_and_web_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ratings.md"
            path.write_text("[ ] 1  First\n[ ] 2  Second\n")
            feedback_server.set_mark(path, 1, "=", reason="already knew")
            review_feedback.set_mark(path, 2, "+")
            feedback_server.set_mark(path, 2, saved=True)
            review_feedback.set_mark(path, 1, note="familiar")
            _, entries = ingest_feedback.parse_feedback_file(path.read_text())
            self.assertEqual(entries[0]["reason"], "already knew")
            self.assertEqual(entries[0]["note"], "familiar")
            self.assertTrue(entries[1]["saved"])
            self.assertEqual(entries[1]["mark"], "+")

    def test_failed_sweep_preserves_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger"
            original = '{"run_id":"prior"}\n'
            ledger.write_text(original)
            with self.assertRaises(TypeError):
                ingest_feedback.rewrite_ledger(ledger, {"prior"}, [{"unserializable": set()}])
            self.assertEqual(ledger.read_text(), original)

    def test_configured_term_excludes_seed(self):
        with patch.object(scout_feedback, "redact_terms", return_value=("redacted", 1)):
            self.assertEqual(scout_feedback.public_topic("Confidential"), "")
