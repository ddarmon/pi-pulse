import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

SOURCES = Path(__file__).resolve().parents[1] / "sources"
sys.path.insert(0, str(SOURCES))
from profile_review import render


class TestProfileReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_script(self, name, *args):
        subprocess.run([sys.executable, str(SOURCES / name), *args], check=True,
                       cwd=self.root, capture_output=True, text=True)

    def test_seven_days_and_overlapping_memos(self):
        today = date.today()
        first = today - timedelta(days=6)
        for offset in range(-1, 8):
            path = self.root / "logs" / str(today - timedelta(days=offset))
            path.mkdir(parents=True)
            (path / "memo.md").write_text(f"Repeated [activity {first}]")
        (self.root / "digest").write_text(f"- [{today}] (++) Valued\n- [{today}] (-) Skip")
        self.run_script("build_suggest_input.py", "--digest", "digest")
        bundle = (self.root / ".tmp/suggest_input.md").read_text()
        self.assertEqual(bundle.count("Repeated"), 7)
        self.assertIn(f"[A7 {first}]", bundle)
        self.assertIn(f"[F1 {today}]", bundle)
        self.assertNotIn("[F2", bundle)
        profile = self.root / "profile"
        profile.write_text("## Topics\n- Stable\n")
        (self.root / "updates").write_text(f"""PROPOSAL: DEMOTE
Target: - Stable
---
PROPOSAL: ADD
Section: ## Topics
Text: - Same date
Evidence: [A1 {first}] [A7 {first}]
---
PROPOSAL: ADD
Section: ## Topics
Text: - Separate dates
Evidence: [A1 {first}] [F1 {today}]
---
PROPOSAL: EDIT
Target: - Stable
Text: - Unknown
Evidence: [A99 {today}]
""")
        self.run_script("apply_updates.py", "--auto", "--proposals", "updates",
                        "--profile", "profile", "--report", "report.json",
                        "--evidence-input", ".tmp/suggest_input.md")
        self.assertEqual(profile.read_text(), "## Topics\n- Stable\n- Separate dates\n")
        self.assertEqual(len(json.loads((self.root / "report.json").read_text())["left_for_reader"]), 3)

    def test_review_only_dates_matching_wording(self):
        profile = self.root / "profile"
        original = "- Unknown\n- Known\n- Old\n## Avoid\n- Hidden"
        profile.write_text(original)
        (self.root / "2026-01-01.md").write_text("- Old")
        (self.root / "2026-01-02.json").write_text(json.dumps({"applied": [
            {"type": "ADD", "text": "- Known", "evidence": "[A1 2026-01-01] [A2 2026-01-01]"},
            {"type": "ADD", "text": "- Removed", "evidence": "2025-12-12"},
        ]}))
        result = render(profile, self.root, self.root, date(2026, 2, 1))
        self.assertLess(result.index("- Old"), result.index("- Known"))
        self.assertIn("Activity on 2026-01-01.", result)
        self.assertIn("Age unknown", result)
        self.assertNotIn("Hidden", result)
        self.assertNotIn("Removed", result)
        self.assertEqual(profile.read_text(), original)
