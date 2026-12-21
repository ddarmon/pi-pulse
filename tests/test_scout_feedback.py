"""Offline pilot assignment, redaction, and outcome tests."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

SOURCES = Path(__file__).resolve().parents[1] / "sources"
sys.path.insert(0, str(SOURCES))

from scout_feedback import report, seed

DAY = date(2026, 12, 21)
RAW = """# Signals 2026-12-21
feedback_queries: 2, 3
feedback_signals: S2,S3
feedback_displaced: numerical integration

## Signal S1
## Signal S2
## Signal S3
"""
KEPT = "## Signal S1\n## Signal S3\n"


class ScoutFeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / "ledger.jsonl"

    def test_assignment_is_stable_without_feedback(self):
        days = [DAY + timedelta(days=i) for i in range(365)]
        arms = [seed(d, "pilot", self.ledger)["assigned"] for d in days]
        self.assertEqual(arms, [seed(d, "pilot", self.ledger)["assigned"] for d in days])
        self.assertTrue(125 < sum(arms) < 240)
        self.assertIsNone(seed(DAY, "on", self.ledger)["seed"])
        with self.assertRaises(ValueError):
            seed(DAY, "bad", self.ledger)

    def test_declarations_are_checked_against_actual_ids(self):
        self.assertEqual(report(RAW, KEPT), {
            "query_ordinals": [2, 3], "candidate_ids": ["S2", "S3"],
            "retained_ids": ["S3"], "displaced_interest": "numerical integration",
        })
        self.assertIsNone(report(RAW.replace("S2,S3", "S9"), KEPT)["candidate_ids"])
        self.assertIsNone(report("", "")["retained_ids"])
        self.assertEqual(report(RAW.replace("S2,S3", "none"), "")["candidate_ids"], [])
        self.assertIsNone(report(RAW.replace("numerical integration", "user@example.com"), KEPT)
                          ["displaced_interest"])

    def test_cli_only_passes_one_safe_positive_and_logs_results(self):
        self.ledger.write_text("\n".join(
            json.dumps({"rating": rating, "title": title, "note": "never use this note",
                        "run_id": str(DAY - timedelta(days=age)) + "-0500"})
            for rating, title, age in [
                (0, "Neutral", 1), (-2, "Avoid", 1), (1, "Old", 15), (2, "Future", -1),
                (1, "x@example.org", 1), (2, "/home/example/file", 1), (2, "secret=hide", 1),
                (1, "Multi\nline", 1), (2, "Sparse matrices (bridge)", 14),
            ]
        ))
        self.assertIsNone(seed(DAY, "off", self.ledger)["seed"])
        log = self.root / "run.json"
        cli = [sys.executable, str(SOURCES / "scout_feedback.py")]
        output = subprocess.check_output(
            [*cli, "seed", "2026-12-21-0500", log, "--ledger", self.ledger],
            env=dict(os.environ, PI_PULSE_SCOUT_FEEDBACK="on"), text=True,
        )
        self.assertEqual(set(json.loads(output)), {"topic", "question"})
        self.assertEqual(json.loads(output)["topic"], "Sparse matrices")
        self.assertNotIn("never use", output + log.read_text())
        raw, kept = self.root / "raw.md", self.root / "kept.md"
        raw.write_text(RAW)
        kept.write_text(KEPT)
        subprocess.check_output([*cli, "report", log, raw, kept])
        self.assertEqual(json.loads(log.read_text())["scout_declared"], report(RAW, KEPT))
