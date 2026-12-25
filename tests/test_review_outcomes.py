"""Synthetic, read-only pilot outcome tests."""

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "sources"))
from review_outcomes import outcome, report

NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
EARLY = "2026-01-06T08:00:00+00:00"
LATE = "2026-01-09T08:00:00+00:00"


class Outcomes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "out").mkdir()
        (self.root / "memory").mkdir()

    def brief(self, day, assigned=True, mode="pilot", seed=True, ids=None):
        run = f"2026-01-{day:02}-0500"
        log = self.root / "logs" / run
        log.mkdir(parents=True)
        pilot = dict(mode=mode, assigned=assigned, seed={"topic": "Example"} if seed else None,
                     scout_declared={"retained_ids": ids})
        (log / "scout-feedback.json").write_text(json.dumps(pilot))
        delivered = dict(delivered_at=run[:10] + "T05:00:00-05:00",
                         cards=[dict(card=1, slot="03", signal="S8"), dict(card=2, slot="04", signal="S2")])
        (log / "delivered.json").write_text(json.dumps(delivered))
        (log / "delivery-seconds.txt").write_text("120")
        path = self.root / "out" / f"{run}.feedback.md"
        path.write_text(f"[++] 1  One\n    first_rated_at: {EARLY}\n    last_edited_at: {EARLY}\n"
                        f"[+] 2  Two\n    first_rated_at: {EARLY}\n    last_edited_at: {LATE}\n")
        return path

    def test_cutoff(self):
        start = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
        cutoff = datetime(2026, 1, 8, 8, tzinfo=timezone.utc)
        for first, last, result in [(EARLY, EARLY, "+"), (EARLY, LATE, "unknown"),
                                    (LATE, LATE, "pending"), (None, EARLY, "unknown"),
                                    (EARLY, None, "unknown")]:
            entry = dict(mark="+", first_rated_at=first, last_edited_at=last)
            self.assertEqual(outcome(entry, start, cutoff), result)
        self.assertEqual(outcome({"mark": ""}, start, cutoff), "pending")
        self.assertEqual(outcome(None, start, cutoff), "unknown")

    def test_report(self):
        self.brief(1, ids=["S8", "S9"])
        self.brief(2, assigned=False).write_text("[ ] 1  One\n[=] 2  Two\n")
        self.brief(3, seed=False)
        self.brief(4)
        self.brief(5, mode="on")
        ledger = self.root / "memory" / "unfetchable_urls.jsonl"
        ledger.write_text(json.dumps(dict(run_id="2026-01-01-0500", category="transport")) + "\n")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        page = report(self.root, NOW)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertIn("| Assigned | 3 | 1 | 2/2 | 1.50 | 120 (3) |", page)
        self.assertIn("| Control | 2 | 0 | 0 | 0 | 0 | 1 | 1 |", page)
        self.assertIn("| Declared picks within assigned | 1 | 1 | 0 | 0 | 0 | 0 | 0 |", page)
        self.assertIn("| transport | 1 | 0 |", page)
        self.assertIn("Of 1 mature seeded briefs, 0 lack", page)

    def test_missing_records_and_filter(self):
        self.brief(1, ids=["S2"])
        self.brief(2).unlink()
        self.brief(3)
        (self.root / "logs/2026-01-03-0500/delivered.json").unlink()
        page = report(self.root, NOW, since=date(2026, 1, 2))
        self.assertIn("Skipped 1 pilot runs", page)
        self.assertIn("| Assigned | 2 | 0 | 0 | 0 | 0 | 0 | 2 |", page)
        self.assertIn("Of 1 mature seeded briefs, 1 lack", page)
        self.assertIn("Source failure ledger unavailable", page)
