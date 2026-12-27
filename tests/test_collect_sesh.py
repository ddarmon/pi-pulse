"""Exercise batch collection against frozen synthetic mirrored homes."""

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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

    def test_only_the_session_itself_is_shown(self):
        self.rollout("a", "child", "nested", child=True)
        self.cache.mkdir()
        old = self.cache / "pulse-excerpts.json"
        old.write_text("private text kept by an earlier version")
        result = self.collect()
        self.assertIn("] first\n", result.stdout)
        self.assertIn("Final answer: reply first", result.stdout)
        self.assertNotIn("nested", result.stdout)  # subagent text is not the reader's
        self.assertNotIn("WARN", result.stderr)
        self.assertFalse(old.exists())
        self.rollout("a", "root", "other")
        self.assertIn("reply other", self.collect().stdout)

    def antigravity(self, base, number, text, folder):
        name = f"00000000-0000-4000-8000-{number:012d}"
        logs = base / "brain" / name / ".system_generated/logs"
        logs.mkdir(parents=True)
        steps = [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT",
             "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "reply " + text},
        ]
        (logs / "transcript_full.jsonl").write_text("".join(
            json.dumps(dict(e, step_index=i, status="DONE", created_at=self.timestamp)) + "\n"
            for i, e in enumerate(steps)))
        db = sqlite3.connect(base / "conversation_summaries.db")
        with contextlib.closing(db), db:
            db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id, title, "
                       "preview, workspace_uris, parent_conversation_id, agent_name)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, '', ?, '', '')",
                       (name, text, json.dumps(["file://" + folder])))
        return name

    def test_antigravity_outside_a_panel(self):
        base = self.root.parent / "archive/machines/a/agy/data"
        base.mkdir(parents=True)
        self.antigravity(base, 1, "direct question", "/work")
        self.antigravity(base, 2, "scratch question", "/private/tmp/x")
        self.antigravity(base, 3, "fanned question", "/home/sesh-panel/work/p/agy")
        panels = self.root.parent / "panels"
        panels.mkdir()
        (panels / "p.json").write_text(json.dumps({
            "id": "p", "native": "pi", "sessions": {"pi": "elsewhere"},
            "rounds": [{"id": "r", "question": "old", "time": 0, "answers": {}}]}))

        def collect(*args):
            return subprocess.run(
                [sys.executable, str(SCRIPT), "--archive-root", str(self.root.parent / "archive"),
                 "--shim-dir", str(self.root.parent / "shim"), "--sesh-cache-dir", str(self.cache),
                 "--panel-dir", str(panels), *args], capture_output=True, text=True, check=True)
        result = collect()
        self.assertIn("### a | agy | ", result.stdout)
        self.assertIn("] direct question\n", result.stdout)
        self.assertIn("Final answer: reply direct question", result.stdout)
        self.assertNotIn("scratch question", result.stdout)
        self.assertNotIn("fanned question", result.stdout)
        self.assertNotIn("WARN", result.stderr)

        # Without its index row a conversation's folder is unknown.
        db = sqlite3.connect(base / "conversation_summaries.db")
        with contextlib.closing(db), db:
            db.execute("DELETE FROM conversation_summaries WHERE title = 'scratch question'")
        result = collect()
        self.assertIn("WARN: skipped 1 Antigravity", result.stderr)
        self.assertNotIn("scratch question", result.stdout)
        self.assertIn("] direct question\n", result.stdout)

    def test_temporary_folders_are_skipped(self):
        path = self.rollout("b", "scratch", "synthetic")
        path.write_text(path.read_text().replace('"/work"', '"/private/tmp/x"'))
        result = self.collect()
        self.assertNotIn("synthetic", result.stdout)
        self.assertIn("temporary=1", result.stderr)

    def test_panel_answer_joins_its_lead(self):
        copy = self.rollout("b", "copy", "duplicate")
        copy.write_text(copy.read_text().replace('"shared"', '"copy"'))
        panels = self.root.parent / "panels"
        panels.mkdir()
        answers = {n: {"status": "ready", "text": "view from " + n} for n in ("claude", "agy")}
        answers["pi"] = {"status": "ready", "text": "reply first"}
        (panels / "p.json").write_text(json.dumps({
            "id": "p", "native": "pi", "sessions": {"pi": "shared", "codex": "copy"},
            "rounds": [{"id": "r", "question": "first", "time": 0, "answers": answers}]}))
        result = self.collect("--panel-dir", str(panels))
        self.assertEqual(result.stdout.count("view from"), 1)
        for text in ("duplicate", "reply first"):
            self.assertNotIn(text, result.stdout)
        self.assertIn("p=0.500", result.stderr)
        self.assertIn("panel_copies=1", result.stderr)
        self.assertEqual(result.stdout, self.collect("--panel-dir", str(panels)).stdout)

    def test_prompt_sent_by_another_agent_is_labeled(self):
        prompt = "Please pause the overnight benchmark now and report the last finished item to me"
        self.rollout("a", "root", prompt)
        sender = self.rollout("b", "sender", "coordinate the machines")
        call = {"type": "response_item", "payload": {
            "type": "function_call", "name": "shell", "call_id": "c",
            "arguments": json.dumps({"command": ["rex", "send", prompt]})}}
        sender.write_text(sender.read_text().replace('"shared"', '"sender"')
                          + json.dumps(dict(call, timestamp=self.timestamp)) + "\n")
        # The sender counts even when its own host is not being briefed on.
        result = self.collect("--host", "a")
        self.assertIn("(from another agent) Please pause", result.stdout)
        self.assertIn("run by another agent", result.stdout)
        self.assertIn("1 of 1 turns sent by agents", result.stderr)
        self.assertNotIn("from another agent", self.collect("--host", "b").stdout)

    def test_prompt_scheduled_before_the_window_by_a_subagent(self):
        prompt = "Please check the overnight benchmark now and report the last finished item to me"
        self.rollout("a", "root", prompt)
        self.timestamp = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        sender = self.rollout("b", "sender", "plan the week")
        child = self.rollout("b", "child", "schedule it", child=True)
        for path in (sender, child):
            path.write_text(path.read_text().replace('"shared"', '"sender"'))
        call = {"type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "exec", "call_id": "c",
            "input": f"await tools.automations_update({{prompt: `{prompt}`}})"}}
        with child.open("a") as out:
            out.write(json.dumps(dict(call, timestamp=self.timestamp)) + "\n")
        self.assertIn("(from another agent) Please check", self.collect("--since", "7").stdout)

    def fake_sesh(self, body):
        fake = self.root.parent / "sesh"
        fake.write_text(f"#!{sys.executable}\nimport json, sys\nreal = {shutil.which('sesh')!r}\n{body}")
        fake.chmod(0o755)
        return str(fake)

    def test_without_batch_export_the_brief_goes_on(self):
        """An old sesh, a crash halfway, and a format this script does not know."""
        listing = """
import subprocess
if "export" not in sys.argv:
    sys.exit(subprocess.call([real, *sys.argv[1:]]))
"""
        line = json.dumps({"format": 1, "provider": "codex", "id": "shared", "host": "a",
                           "project_path": "/work", "summary": "partial", "model": "m",
                           "timestamp": self.timestamp, "messages": []})
        panels = self.root.parent / "panels"
        panels.mkdir()
        (panels / "p.json").write_text(json.dumps({
            "id": "p", "native": "pi", "sessions": {},
            "rounds": [{"id": "r", "question": "still here", "time": datetime.now().timestamp(),
                        "answers": {}}]}))
        for body, reason in (
            ('print("sesh: error: unrecognized arguments", file=sys.stderr); sys.exit(2)', "unrecognized arguments"),
            (listing + 'print("no such option", file=sys.stderr); sys.exit(2)', "no such option"),
            (listing + f"print({line!r}); sys.exit(1)", "no message"),
            (listing + f"print({line.replace(chr(34) + 'format' + chr(34) + ': 1', chr(34) + 'format' + chr(34) + ': 2')!r})",
             "unknown format 2"),
        ):
            with self.subTest(reason=reason):
                result = self.collect("--sesh", self.fake_sesh(body), "--panel-dir", str(panels))
                self.assertEqual(result.stderr.count("WARN: "), 1)
                self.assertIn("sesh 0.29.0 or later", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn("(session history could not be read", result.stdout)
                self.assertNotIn("partial", result.stdout)
                self.assertIn("still here", result.stdout)

    def test_sesh_is_asked_for_every_panel_member(self):
        # Grouped, sesh lists one session per panel, and the collector could
        # not tell copies from the conversation a panel was asked in.
        fake = self.fake_sesh("""
import os
if "sessions" in sys.argv and "--ungrouped" not in sys.argv:
    sys.exit("grouped")
os.execv(real, [real, *sys.argv[1:]])
""")
        self.assertNotIn("WARN", self.collect("--sesh", fake).stderr)

    def test_unreadable_session_is_a_warning(self):
        path = self.rollout("a", "second", "second")
        path.write_text(path.read_text().replace('"shared"', '"second"'))
        self.collect()
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        result = self.collect()
        self.assertIn("WARN: sesh export failed: codex second: PermissionError", result.stderr)
        self.assertIn("Final answer: (export failed)", result.stdout)
        self.assertIn("reply first", result.stdout)

    def test_what_sesh_skips_is_a_warning(self):
        damaged = self.rollout("b", "damaged", "damaged")
        damaged.write_text(damaged.read_text().replace('"/work"', '["/work"]'))
        result = self.collect()
        self.assertEqual(result.stderr.count("WARN: sesh: skipped "), 1)
        self.assertIn("reply first", result.stdout)

    def test_this_machine(self):
        home = self.root / "a"
        env = {**os.environ, "HOME": str(home), "XDG_CACHE_HOME": str(self.cache)}
        result = subprocess.run([sys.executable, str(SCRIPT), "--sesh", shutil.which("sesh")],
                                capture_output=True, text=True, check=True, env=env)
        self.assertIn("### codex | ", result.stdout)
        self.assertIn("reply first", result.stdout)
        self.assertNotIn("WARN", result.stderr)

    def test_budget_is_reported(self):
        result = self.collect("--max-bytes", "10")
        self.assertIn("omitted=1", result.stderr)
        self.assertIn("omitted to fit", result.stdout)

    def test_distinct_sources_and_hosts(self):
        second = self.rollout("a", "second", "second")
        second.with_name("alias.jsonl").symlink_to(second)
        self.rollout("b", "third", "third")
        result = self.collect()
        for text in ("first", "second", "third"):
            self.assertEqual(result.stdout.count("reply " + text), 1)
        selected = self.collect("--host", "b").stdout
        self.assertIn("reply third", selected)
        self.assertNotIn("reply first", selected)

    def test_a_copy_outside_the_window_is_left_out(self):
        self.timestamp = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        self.rollout("a", "older", "stale")
        result = self.collect("--since", "7")
        self.assertIn("reply first", result.stdout)
        self.assertNotIn("stale", result.stdout)
