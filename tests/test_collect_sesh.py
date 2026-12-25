"""Exercise batch collection against frozen synthetic mirrored homes."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "sources" / "collect_sesh.py"


@unittest.skipUnless(shutil.which("sesh"), "requires a sesh installation")
class BatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "hosts"
        self.cache = self.root.parent / "cache"
        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.rollout("a", "root", "first")
        if "0.27.0 batch" not in self.collect().stderr:
            self.skipTest("requires sesh 0.27.0 in a virtualenv")

    def rollout(self, host, name, text, child=False):
        directory = self.root / host / ".codex/sessions"
        directory.mkdir(parents=True, exist_ok=True)
        header = {"id": "shared", "cwd": "/work"}
        if child:
            header.update(id="agent", thread_source="subagent", parent_thread_id="shared")
        entries = [
            {"type": "session_meta", "payload": header},
            {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "reply " + text}]}},
        ]
        path = directory / (name + ".jsonl")
        path.write_text("".join(json.dumps(dict(e, timestamp=self.timestamp)) + "\n"
                                for e in entries))
        return path

    def collect(self, *args, check=True):
        return subprocess.run([sys.executable, str(SCRIPT), "--aggregation-root", str(self.root),
                               "--sesh-cache-dir", str(self.cache), *args],
                              capture_output=True, text=True, check=check)

    def test_equivalence_and_invalidation(self):
        self.rollout("a", "child", "nested", child=True)
        result = self.collect()
        self.assertIn("nested", result.stdout)
        self.assertEqual(result.stdout, self.collect("--cli-only").stdout)
        self.assertIn("cache_hits=1", self.collect().stderr)
        self.rollout("a", "child", "edited", child=True)
        self.assertIn("edited", self.collect().stdout)
        self.rollout("a", "root", "other")
        self.assertIn("reply other", self.collect().stdout)
        limited = self.collect("--max-chars", "40")
        self.assertIn("cache_hits=0", limited.stderr)
        self.assertEqual(limited.stdout, self.collect("--cli-only", "--max-chars", "40").stdout)
        self.assertEqual((self.cache / "pulse-excerpts.json").stat().st_mode & 0o077, 0)

    def test_distinct_sources_and_hosts(self):
        second = self.rollout("a", "second", "second")
        second.with_name("alias.jsonl").symlink_to(second)
        self.rollout("b", "third", "third")
        result = self.collect()
        self.assertIn("duplicate_sources=1", result.stderr)
        for text in ("first", "second", "third"):
            self.assertEqual(result.stdout.count("reply " + text), 1)
        selected = self.collect("--host", "b").stdout
        self.assertIn("reply third", selected)
        self.assertNotIn("reply first", selected)

    def test_cli_skips_ambiguous_ids_and_keeps_the_rest(self):
        self.rollout("b", "third", "third")
        other = self.rollout("b", "other", "unique")
        other.write_text(other.read_text().replace('"shared"', '"distinct"'))
        result = self.collect("--cli-only")
        self.assertEqual(result.stderr.count("WARN: skipped a session"), 2)
        self.assertIn("reply unique", result.stdout)
        for text in ("first", "third"):
            self.assertNotIn("reply " + text, result.stdout)
