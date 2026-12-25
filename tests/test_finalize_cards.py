"""Offline regression checks for the post-expand gate."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sources"))

import build_recent_pulses
from finalize_cards import finalize, finalize_all

URL = "https://arxiv.org/abs/2001.00001"
LINK = f"[A paper]({URL})"


class FinalizeTests(unittest.TestCase):
    def test_planned_category_and_evidence(self):
        for planned, suffix in [
            ("tracked", ""), ("adjacent", " (adjacent)"), ("bridge", " (bridge)"),
            ("follow-up of 2026-01-01-0500", " (follow-up)"),
        ]:
            with self.subTest(planned=planned):
                body = f"## A title (follow-up) (adjacent)\n\n{LINK} reports results.\n\nTry it."
                result = finalize(body, planned, URL, "fetch")
                self.assertEqual(result, f"## A title{suffix}\n\n*Evidence: arXiv abstract*\n\n"
                                         f"{LINK} reports results.\n\nTry it.\n")
                self.assertEqual(finalize(result, planned, URL, "fetch"), result)
                _, lines = build_recent_pulses.parse_cards(result)[0]
                self.assertEqual(build_recent_pulses.extract_first_sentence(lines), "A paper reports results.")

    def test_other_grounding(self):
        for url, mode, label in [
            (URL, "search-fallback", "Search snippets"),
            (URL.replace("/abs/", "/html/"), "fetch", "Source page"),
            (URL.replace("/abs/", "/pdf/"), "fetch", "Source page"),
            ("https://example.org/abs/foo?x=1&y=2", "fetch", "Source page"),
        ]:
            result = finalize(f"## Title\n\nRead [it]({url}).", "tracked", url, mode)
            self.assertIn(f"*Evidence: {label}*", result)

    def test_rejections(self):
        for prose in [
            URL, f"[]({URL})", LINK.replace("2001.00001", "2001.00002"), f"First.\n\n{LINK}",
            f"{LINK} and {LINK}", f"{LINK} and https://example.org", f"{LINK} and [extra](/path)",
            f"`{LINK}`", f"!{LINK}", f"{LINK}\n\n## Extra card", "",
        ]:
            with self.subTest(prose=prose), self.assertRaises(ValueError):
                finalize(f"## Title\n\n{prose}", "tracked", URL, "fetch")

    def test_preserve_model_drop_and_isolate_invalid_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slots = ["01", "03", "04", "05"]
            (root / "manifest.tsv").write_text("".join(f"{s}\ttracked\t{URL}\n" for s in slots))
            marker = "DROPPED slot=03 reason=weak evidence"
            valid = f"## Example\n\n{LINK}."
            for s, text in zip(slots, ["Bad", marker, valid, valid]):
                directory = root / s
                directory.mkdir()
                (directory / "body.md").write_text(text)
                (directory / "err.log").write_text("existing log")
                if s != "05":
                    (directory / "grounding").write_text("fetch")
            finalize_all(root)
            for s in ["01", "05"]:
                self.assertFalse((root / s / "body.md").exists())
                self.assertTrue((root / s / "rejected.md").exists())
                self.assertIn(f"existing log\nDROPPED slot={s} reason=invalid-card",
                              (root / s / "err.log").read_text())
            self.assertEqual((root / "03/body.md").read_text(), marker)
            self.assertIn("*Evidence: arXiv abstract*", (root / "04/body.md").read_text())
