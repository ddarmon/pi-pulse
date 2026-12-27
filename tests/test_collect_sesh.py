"""Exercise batch collection against frozen synthetic mirrored homes."""

import contextlib
import json
import re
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
        stderr = self.collect().stderr
        # A sesh upgrade must fail here. Skipping hid that nothing was tested.
        self.assertNotIn("batch export supports only", stderr)
        if " batch\n" not in stderr:
            self.skipTest("requires sesh in its own virtualenv")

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

    def collect(self, *args, check=True, script=SCRIPT):
        return subprocess.run([sys.executable, str(script), "--aggregation-root", str(self.root),
                               "--sesh-cache-dir", str(self.cache), *args],
                              capture_output=True, text=True, check=check)

    def test_equivalence_and_invalidation(self):
        self.rollout("a", "child", "nested", child=True)
        result = self.collect()
        self.assertNotIn("nested", result.stdout)  # subagent text is not the reader's
        self.assertIn("- [", result.stdout)
        self.assertEqual(result.stdout, self.collect("--cli-only").stdout)
        self.assertIn("cache_hits=1", self.collect().stderr)
        self.rollout("a", "root", "other")
        changed = self.collect()
        self.assertIn("cache_hits=0", changed.stderr)
        self.assertIn("reply other", changed.stdout)
        self.assertEqual((self.cache / "pulse-excerpts.json").stat().st_mode & 0o077, 0)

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
        self.assertEqual(result.stdout, collect("--cli-only").stdout)
        self.assertIn("cache_hits=1", collect().stderr)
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

    def test_other_sesh_version_warns_and_uses_the_cli(self):
        sources = self.root.parent / "sources"
        shutil.copytree(SCRIPT.parent, sources)
        script = sources / SCRIPT.name
        text, count = re.subn(r'(?m)^BATCH_VERSION = .*', 'BATCH_VERSION = "0.0.0"', script.read_text())
        self.assertEqual(count, 1)
        script.write_text(text)
        result = self.collect(script=script)
        self.assertEqual(result.stderr.count("WARN: sesh is "), 1)
        self.assertIn("supports only 0.0.0", result.stderr)
        self.assertIn("# sesh CLI", result.stderr)
        self.assertIn("reply first", result.stdout)
        self.assertNotIn("WARN", self.collect("--cli-only").stderr)

    def test_budget_is_reported(self):
        result = self.collect("--max-bytes", "10")
        self.assertIn("omitted=1", result.stderr)
        self.assertIn("omitted to fit", result.stdout)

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
