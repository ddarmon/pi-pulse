"""Security-regression tests for the lethal-trifecta hardening."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "sources"))

import audit_egress  # noqa: E402
import log_capability  # noqa: E402
import privacy  # noqa: E402
import prune_history  # noqa: E402
import url_policy  # noqa: E402


class PrivacyScrubTests(unittest.TestCase):
    def test_local_private_terms_are_optional_literal_and_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            memo = root / "memo.md"
            memo.write_text("Synthetic.Term Data and SyntheticXTerm")
            cmd = [sys.executable, str(REPO / "sources/scrub_memo.py"), str(memo)]
            plain = subprocess.run(cmd, cwd=root, text=True, capture_output=True, check=True)
            self.assertEqual(plain.stdout.strip(), memo.read_text())
            (root / "memory").mkdir()
            (root / "memory/private_terms.txt").write_text("synthetic.term\n\n SYNTHETIC.TERM data  \n")
            result = subprocess.run(cmd, cwd=root, text=True, capture_output=True, check=True)
            self.assertEqual(result.stdout.strip(), "[redacted-term] and SyntheticXTerm")
            self.assertNotIn("synthetic.term", result.stderr.lower())


    def test_redacts_email_home_path_and_key_shapes(self) -> None:
        source = (
            "Contact david@example.com about /Users/david/private/project.\n"
            "BRAVE_API_KEY=brv-abcdefghijklmnopqrstuvwxyz123456\n"
        )
        scrubbed, counts = privacy.redact_text(source)
        self.assertNotIn("david@example.com", scrubbed)
        self.assertNotIn("/Users/david", scrubbed)
        self.assertNotIn("brv-abcdefghijklmnopqrstuvwxyz", scrubbed)
        self.assertIn("[redacted-email]", scrubbed)
        self.assertIn("[redacted-home-path]", scrubbed)
        self.assertGreaterEqual(sum(counts.values()), 3)

    def test_plain_public_topics_are_unchanged(self) -> None:
        source = "- Reading numerical linear algebra and Rust release notes.\n"
        scrubbed, counts = privacy.redact_text(source)
        self.assertEqual(scrubbed, source)
        self.assertEqual(counts, {})

    def test_author_handle_urls_are_not_mangled_as_emails(self) -> None:
        source = (
            "https://medium.com/@michael.hannecke/on-device-llm-runtimes\n"
            "https://www.youtube.com/@3blue1brown/videos\n"
        )
        scrubbed, counts = privacy.redact_text(source)
        self.assertEqual(scrubbed, source)
        self.assertEqual(counts, {})

    def test_redacts_bsa_key_and_prefixed_assignment(self) -> None:
        source = (
            "BRAVE_API_KEY=BSAabcdefghijklmnopqrstuvwx\n"
            "MY_ACCESS_TOKEN: hunter2secret\n"
        )
        scrubbed, counts = privacy.redact_text(source)
        self.assertNotIn("BSAabcdefghijklmnopqrstuvwx", scrubbed)
        self.assertNotIn("hunter2secret", scrubbed)
        self.assertIn("MY_ACCESS_TOKEN", scrubbed)
        self.assertGreaterEqual(sum(counts.values()), 2)


class UrlPolicyTests(unittest.TestCase):
    def test_accepts_normal_public_links(self) -> None:
        self.assertEqual(
            url_policy.validate_public_url("https://example.com/paper?q=linear+algebra"),
            "https://example.com/paper?q=linear+algebra",
        )

    def test_rejects_dangerous_url_shapes(self) -> None:
        bad = (
            "javascript:alert(1)",
            "https://user:pass@example.com/",
            "http://127.0.0.1:8765/",
            "http://localhost/",
            "https://example.com:8443/",
            "https://<domain",
            "https://example.com/?q=" + "x" * 513,
            # A doubled scheme parses as the single-label host `https`; a
            # live run committed one and degraded to a search snippet.
            "https://https://arxiv.org/html/2512.16959v1",
            "https://intranet/paper",
        )
        for value in bad:
            with self.subTest(value=value), self.assertRaises(url_policy.UrlPolicyError):
                url_policy.validate_public_url(value)


class SplitPlanManifestTests(unittest.TestCase):
    def run_split(self, plan: str, signals: str) -> subprocess.CompletedProcess[str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        plan_path = root / "plan.md"
        signals_path = root / "signals.md"
        out_dir = root / "expand"
        plan_path.write_text(plan)
        signals_path.write_text(signals)
        env = os.environ.copy()
        env["RUN_ID"] = "2026-08-08-0500"
        self.last_out_dir = out_dir
        return subprocess.run(
            [
                sys.executable,
                str(REPO / "sources" / "split_plan.py"),
                str(plan_path),
                str(out_dir),
                "--signals",
                str(signals_path),
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_bind_by_id_and_reject_conflicting_source(self) -> None:
        sheet = """## Signal S5
- url: https://arxiv.org/abs/2001.00002
- title: Example study A
## Signal S6
- url: https://arxiv.org/abs/2001.00001
- title: Example study B
"""
        plan = "# Plan 2026-01-01\n## Card 3 (tracked)\n- **Signal:** S6\n"
        result = self.run_split(plan, sheet)
        self.assertEqual(result.stdout, "03\ttracked\thttps://arxiv.org/abs/2001.00001\n")
        slot = (self.last_out_dir / "03" / "slot.md").read_text()
        self.assertIn("- **Topic:** Example study B", slot)
        self.assertIn("- **Source URL:** https://arxiv.org/abs/2001.00001", slot)
        for field in ("- **Source URL:** https://arxiv.org/abs/2001.00002",
                      "- **Topic:** Example study A",
                      "- **Signal:** S5", "- **Title:** Different"):
            with self.subTest(field=field):
                self.assertIn("DROPPED slot=03", self.run_split(plan + field, sheet).stderr)
        self.assertEqual(self.run_split(plan, sheet + sheet).stdout, "")
        self.assertEqual(self.run_split(plan + plan, sheet).stdout, "")
        self.assertEqual(self.run_split(plan + plan.replace("Card 3", "Card 4"), sheet).stdout,
                         result.stdout)

    def test_manifest_has_slot_tag_and_verified_url(self) -> None:
        plan = """# Plan 2026-08-08

**Today's theme:** Safe handoffs

## Card 1 (tracked)
- **Signal:** S1
- **Source URL:** https://example.com/paper
"""
        signals = """# Signals 2026-08-08

## Signal S1
- url: https://example.com/paper
"""
        result = self.run_split(plan, signals)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "01\ttracked\thttps://example.com/paper\n")

    def test_invalid_committed_url_is_dropped(self) -> None:
        plan = """# Plan 2026-08-08

**Today's theme:** Safe handoffs

## Card 1 (tracked)
- **Signal:** S1
- **Source URL:** http://127.0.0.1:8765/
"""
        signals = """# Signals 2026-08-08

## Signal S1
- url: http://127.0.0.1:8765/
"""
        result = self.run_split(plan, signals)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("invalid Source URL", result.stderr)

    def test_missing_signal_is_dropped(self) -> None:
        plan = """# Plan 2026-08-08

**Today's theme:** Safe handoffs

## Card 1 (tracked)
- **Title:** Missing target
"""
        result = self.run_split(plan, "# Signals 2026-08-08\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing, unknown or ambiguous Signal", result.stderr)

    def test_slot_is_scrubbed_before_expand_receives_it(self) -> None:
        plan = """# Plan 2026-08-08

**Today's theme:** Safe handoffs

## Card 1 (tracked)
- **Signal:** S1
- **Source URL:** https://example.com/paper
- **Rationale:** Contact david@example.com from /Users/david/private.
"""
        signals = """# Signals 2026-08-08

## Signal S1
- url: https://example.com/paper
"""
        result = self.run_split(plan, signals)
        self.assertEqual(result.returncode, 0, result.stderr)
        slot = (self.last_out_dir / "01" / "slot.md").read_text()
        self.assertNotIn("david@example.com", slot)
        self.assertNotIn("/Users/david", slot)
        self.assertIn("[redacted-email]", slot)


class SignalFilterTests(unittest.TestCase):
    def run_filter(self, root: Path, sheet: str, ledger: list[dict]) -> subprocess.CompletedProcess[str]:
        signals = root / "signals.md"
        signals.write_text(sheet)
        unfetchable = root / "unfetchable.jsonl"
        unfetchable.write_text("".join(json.dumps(row) + "\n" for row in ledger))
        return subprocess.run(
            [
                sys.executable,
                str(REPO / "sources" / "filter_signals.py"),
                str(signals),
                "--seen",
                str(root / "seen.jsonl"),
                "--unfetchable",
                str(unfetchable),
                "--as-of", "2026-08-26",
            ],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_host_with_repeated_failures_is_blocked_for_new_urls(self) -> None:
        # The failing host, not the committed alias, is what recurs: an
        # MDPI paper 403'd across two papers and a doi.org alias in one
        # fortnight, and every fresh URL looked unseen.
        sheet = (
            "# Signals 2026-08-26\n\n"
            "## Signal S1\n- url: https://www.mdpi.com/2227-7390/14/16/9001\n\n"
            "## Signal S2\n- url: https://arxiv.org/abs/2508.01234\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self.run_filter(
                root,
                sheet,
                [
                    {"date": "2026-08-24", "reason": "primary-fetch-failed: HTTP 403",
                     "url": "https://doi.org/10.3390/math14152702", "host": "www.mdpi.com"},
                    {"date": "2026-08-25", "reason": "primary-fetch-failed: HTTP 403",
                     "url": "https://www.mdpi.com/2227-9091/13/8/155", "host": "www.mdpi.com"},
                ],
            )
            self.assertEqual(result.returncode, 0)
            self.assertIn("reason=unfetchable-host", result.stderr)
            self.assertNotIn("mdpi.com/2227-7390/14/16/9001", result.stdout)
            self.assertIn("https://arxiv.org/abs/2508.01234", result.stdout)

    def test_only_recent_distinct_denials_in_different_runs_block_a_host(self) -> None:
        sheet = "## Signal S1\n- url: https://arxiv.org/abs/2001.00002\n"
        failure = {"url": "https://arxiv.org/abs/2001.00001", "date": "2026-08-25",
                   "reason": "primary-fetch-failed: HTTP 403"}
        other = dict(failure, url="https://arxiv.org/abs/2001.00002", date="2026-08-24")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for extra in (dict(other, reason="source topic mismatch"),
                          dict(other, date="2026-08-12"),
                          dict(other, reason="primary-fetch-failed: HTTP 503")):
                self.assertEqual(self.run_filter(root, sheet, [failure, extra]).stdout, sheet)
            for extra in (dict(other, date="2026-08-25"),
                          dict(other, reason="writer guesses HTTP 403"),
                          dict(other, failed_url=failure["url"])):
                fresh = sheet.replace("2001.00002", "2608.01234")
                self.assertEqual(self.run_filter(root, fresh, [failure, extra]).stdout, fresh)

    def test_github_stubs_only_exclude_their_own_urls(self) -> None:
        sheet = "## Signal S1\n- url: https://github.com/org/repo/issues/1\n"
        fresh = "## Signal S2\n- url: https://github.com/org/other/issues/3\n"
        rows = [{"date": "2026-08-25", "reason": "JavaScript stub",
                 "url": f"https://github.com/org/repo/issues/{i}"} for i in (1, 2)]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(self.run_filter(root, sheet + fresh, rows).stdout, fresh)
            ledger = root / "unfetchable.jsonl"
            before = ledger.read_bytes()
            result = subprocess.run(
                [sys.executable, str(REPO / "sources/filter_signals.py"), "--recent-unavailable",
                 "--as-of", "2026-08-26", "--unfetchable", str(ledger)],
                capture_output=True, text=True, check=True)
            self.assertIn(rows[0]["url"], result.stdout)
            self.assertNotIn("Host:", result.stdout)
            self.assertEqual(before, ledger.read_bytes())

    def test_single_failure_does_not_ban_a_host(self) -> None:
        sheet = "# Signals 2026-08-26\n\n## Signal S1\n- url: https://www.mdpi.com/2227-7390/14/16/9001\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self.run_filter(
                root,
                sheet,
                [{"date": "2026-08-25", "reason": "primary-fetch-failed: HTTP 403",
                     "url": "https://www.mdpi.com/2227-9091/13/8/155", "host": "www.mdpi.com"}],
            )
            self.assertEqual(result.returncode, 0)
            self.assertIn("https://www.mdpi.com/2227-7390/14/16/9001", result.stdout)

    def test_doi_resolver_is_never_blocked_as_a_host(self) -> None:
        # Blocking the resolver would ban every DOI-addressed source over
        # failures that belong to the publishers behind it.
        sheet = "# Signals 2026-08-26\n\n## Signal S1\n- url: https://doi.org/10.1000/fresh\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self.run_filter(
                root,
                sheet,
                [
                    {"date": "2026-08-24", "reason": "primary-fetch-failed: HTTP 403",
                     "url": "https://doi.org/10.1000/one"},
                    {"date": "2026-08-25", "reason": "primary-fetch-failed: HTTP 403",
                     "url": "https://doi.org/10.1000/two"},
                ],
            )
            self.assertEqual(result.returncode, 0)
            self.assertIn("https://doi.org/10.1000/fresh", result.stdout)

    def test_arxiv_wrapper_pages_are_rewritten_to_the_abstract(self) -> None:
        # A pith.science review page answered expand with a 202 stub and the
        # bridge card dropped; the arXiv abstract is the primary source.
        sheet = (
            "# Signals 2026-10-27\n\n"
            "## Signal S1\n- url: https://pith.science/paper/2505.18373\n- title: t\n\n"
            "## Signal S2\n- url: https://www.alphaxiv.org/abs/2609.16338v2\n\n"
            "## Signal S3\n- url: https://pith.science/\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self.run_filter(root, sheet, [])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("- url: https://arxiv.org/abs/2505.18373\n- title: t", result.stdout)
            self.assertIn("- url: https://arxiv.org/abs/2609.16338v2", result.stdout)
            self.assertNotIn("pith.science/paper", result.stdout)
            # A wrapper page that names no paper is left alone.
            self.assertIn("- url: https://pith.science/\n", result.stdout)
            self.assertIn("REWROTE signal=S1", result.stderr)

    def test_rewritten_wrapper_is_checked_against_the_seen_ledger(self) -> None:
        sheet = "# Signals 2026-10-27\n\n## Signal S1\n- url: https://pith.science/paper/2505.18373\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "seen.jsonl").write_text(
                json.dumps({"url": "https://arxiv.org/abs/2505.18373"}) + "\n"
            )
            result = self.run_filter(root, sheet, [])
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("reason=seen-url", result.stderr)

    def test_private_url_is_filtered_without_echoing_it_to_logs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            signals = root / "signals.md"
            signals.write_text(
                "# Signals 2026-08-08\n\n"
                "## Signal S1\n"
                "- url: https://example.com/david@example.com\n"
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "sources" / "filter_signals.py"),
                    str(signals),
                    "--seen",
                    str(root / "seen.jsonl"),
                    "--unfetchable",
                    str(root / "unfetchable.jsonl"),
                ],
                cwd=REPO,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("private-url:email", result.stderr)
            self.assertNotIn("david@example.com", result.stderr)


class ModelCatalogTests(unittest.TestCase):
    """The catalog is metadata, not a gate: an unknown id still runs.

    Between 2026-08-15 and 2026-08-26 this pipeline ran with no entry for
    glm-5.2:cloud, so `--thinking off` was omitted rather than sent as
    `reasoning_effort: none` and scout reasoned on every run. Nothing in
    the output showed it.
    """

    GOOD = {
        "id": "glm-5.2:cloud",
        "contextWindow": 1048576,
        "reasoning": True,
        "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low"},
    }

    def check(self, models: list[dict], *requires: tuple[str, str, str, str]) -> subprocess.CompletedProcess[str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        catalog = Path(temp.name) / "models.json"
        catalog.write_text(json.dumps({"providers": {"ollama": {"models": models}}}))
        cmd = [sys.executable, str(REPO / "sources" / "check_models.py"), str(catalog)]
        for req in requires:
            cmd += ["--require", *req]
        return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=False)

    def test_complete_entry_satisfies_the_run(self) -> None:
        result = self.check([self.GOOD], ("scout", "ollama", "glm-5.2:cloud", "off"))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_thinking_map_is_caught(self) -> None:
        entry = {k: v for k, v in self.GOOD.items() if k != "thinkingLevelMap"}
        result = self.check([entry], ("scout", "ollama", "glm-5.2:cloud", "off"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no thinkingLevelMap", result.stderr)

    def test_absent_model_is_caught(self) -> None:
        result = self.check([self.GOOD], ("scout", "ollama", "glm-5.3-flash:cloud", "off"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not in the 'ollama' catalog", result.stderr)

    def test_missing_context_window_is_caught(self) -> None:
        entry = {k: v for k, v in self.GOOD.items() if k != "contextWindow"}
        result = self.check([entry], ("distill", "ollama", "glm-5.2:cloud", ""))
        self.assertEqual(result.returncode, 1)
        self.assertIn("128k default", result.stderr)

    def test_minimal_is_refused_because_the_provider_400s_it(self) -> None:
        result = self.check([self.GOOD], ("scout", "ollama", "glm-5.2:cloud", "minimal"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("never safe", result.stderr)

    def test_unrendered_placeholder_is_caught(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        catalog = Path(temp.name) / "models.json"
        catalog.write_text('{"providers": {"ollama": {"baseUrl": "{{OLLAMA_BASE_URL}}", "models": []}}}')
        result = subprocess.run(
            [sys.executable, str(REPO / "sources" / "check_models.py"), str(catalog)],
            cwd=REPO, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsubstituted placeholder", result.stderr)

    def test_shipped_template_covers_every_default_stage_model(self) -> None:
        # The committed template is what pulse.sh renders; if it stops
        # describing the default model the run fails at preflight.
        template = (REPO / "pi-agent" / "models.json.template").read_text()
        catalog = json.loads(template.replace("{{OLLAMA_BASE_URL}}", "http://localhost:11434/v1"))
        models = {m["id"]: m for m in catalog["providers"]["ollama"]["models"]}
        self.assertIn("glm-5.2:cloud", models)
        glm = models["glm-5.2:cloud"]
        self.assertEqual(glm["thinkingLevelMap"]["off"], "none")
        self.assertIsNone(glm["thinkingLevelMap"]["minimal"])
        self.assertGreater(glm["contextWindow"], 262144)


class UnfetchableLedgerTests(unittest.TestCase):
    def build_run(self, root: Path, slots: list[tuple[str, str, str, str]]) -> Path:
        """Write an expand scratch dir. Each slot is (id, url, grounding, body)."""
        expand = root / "expand"
        expand.mkdir()
        manifest = []
        for slot_id, url, grounding, body in slots:
            manifest.append(f"{slot_id}\ttracked\t{url}")
            slot_dir = expand / slot_id
            slot_dir.mkdir()
            (slot_dir / "slot.md").write_text(f"- **Source URL:** {url}\n")
            (slot_dir / "grounding").write_text(f"{grounding}\n")
            (slot_dir / "body.md").write_text(body)
            (slot_dir / "err.log").write_text("")
        (expand / "manifest.tsv").write_text("\n".join(manifest) + "\n")
        return expand

    def run_append(self, expand: Path, egress: Path | None) -> list[dict]:
        cmd = [sys.executable, str(REPO / "sources" / "append_unfetchable.py"), str(expand),
               "--ledger", str(expand.parent / "ledger.jsonl")]
        if egress is not None:
            cmd += ["--egress-log", str(egress)]
        env = {**os.environ, "RUN_ID": "2026-08-26-0509"}
        result = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def test_snippet_grounded_slot_is_recorded_with_the_failing_host(self) -> None:
        # This card ships, so it never appears in dropped.md. Without this
        # row the refusal leaves no trace any later run can act on.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expand = self.build_run(
                root,
                [
                    ("01", "https://doi.org/10.3390/math14152702", "search-fallback", "## A card\n\nProse.\n"),
                    ("02", "https://example.com/good", "fetch", "## Another\n\nProse.\n"),
                ],
            )
            egress = root / "egress.log"
            egress.write_text(
                json.dumps(
                    {
                        "stage": "expand", "slot": "01", "kind": "fetch", "event": "result",
                        "outcome": "error", "status": 403, "error": "HTTP 403",
                        "host": "www.mdpi.com", "url": "https://www.mdpi.com/2227-7390/14/15/2702",
                    }
                )
                + "\n"
            )
            rows = self.run_append(expand, egress)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["url"], "https://doi.org/10.3390/math14152702")
            # The alias was committed; the publisher behind it is what refused.
            self.assertEqual(rows[0]["host"], "www.mdpi.com")
            self.assertIn("primary-fetch-failed", rows[0]["reason"])
            self.assertEqual(rows[0]["category"], "access-denied")
            ledger = root / "ledger.jsonl"
            ledger.write_text(json.dumps(rows[0]) + "\n")
            self.assertEqual(self.run_append(expand, egress), [])
            ledger.write_text(json.dumps(dict(rows[0], run_id="2026-07-01-0509")) + "\n")
            self.assertEqual(self.run_append(expand, egress), rows)

    def test_model_errors_cannot_establish_access_denial(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expand = self.build_run(root, [
                ("01", "https://example.com/one", "fetch", "DROPPED slot=01 reason=source topic mismatch"),
                ("02", "https://example.com/two", "fetch", "DROPPED slot=02 reason=primary-fetch-failed: HTTP 403"),
                ("03", "https://example.com/three", "fetch", "DROPPED slot=03 reason=invalid-card"),
                ("04", "https://example.com/four", "fetch", "DROPPED slot=04 reason=JavaScript stub"),
            ])
            rows = self.run_append(expand, None)
            self.assertEqual([row["category"] for row in rows], ["planning", "transport", "extraction"])

    def test_source_grounded_cards_are_not_ledgered(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expand = self.build_run(root, [("01", "https://example.com/good", "fetch", "## A card\n\nProse.\n")])
            self.assertEqual(self.run_append(expand, None), [])

    def test_model_drop_still_recorded_without_an_egress_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expand = self.build_run(
                root,
                [("01", "https://example.com/thin", "fetch", "DROPPED slot=01 reason=no substance in source\n")],
            )
            rows = self.run_append(expand, None)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["reason"], "no substance in source")
            self.assertEqual(rows[0]["host"], "example.com")


class PipelineFlagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pulse = (REPO / "pulse.sh").read_text()
        cls.expand = (REPO / "sources" / "expand_slot.sh").read_text()
        cls.suggest = (REPO / "scripts" / "suggest-profile.sh").read_text()

    def test_pure_synthesis_stages_are_sealed(self) -> None:
        sealed = "--no-tools --no-context-files --no-extensions --no-skills"
        self.assertGreaterEqual(self.pulse.count(sealed), 3)  # distill + plan + lede
        self.assertIn(sealed, self.expand)
        self.assertIn(sealed, self.suggest)

    def test_scout_has_only_broker_tools(self) -> None:
        self.assertIn("--no-builtin-tools --tools search,fetch", self.pulse)
        self.assertIn('--extension "$SCOUT_EXTENSION"', self.pulse)
        self.assertNotIn("PI_PULSE_BRAVE_DIR", self.pulse)

    def test_brave_key_is_removed_from_model_environments(self) -> None:
        self.assertGreaterEqual(self.pulse.count("env -u BRAVE_API_KEY"), 3)
        self.assertIn("env -u BRAVE_API_KEY pi", self.expand)
        self.assertNotIn("set -a", self.pulse)
        self.assertNotIn("set -a", self.suggest)

    def test_all_manifest_readers_take_three_fields(self) -> None:
        readers = [line for line in self.pulse.splitlines() if "read -r slot_id" in line]
        # session digests, brief stitch, drop aggregation, grounding census
        self.assertEqual(len(readers), 4)
        for line in readers:
            # Every reader must name all three columns, so a short read can
            # never fold the committed URL into the tag field.
            names = line.split("read -r", 1)[1].split(";", 1)[0].split()
            self.assertEqual(len(names), 3, line)

    def test_snippet_fallback_grounding_is_recorded_and_reported(self) -> None:
        # A fallback card is a real quality degradation that produces no drop,
        # so the run record must state it rather than let it pass unnoticed.
        self.assertIn('echo "search-fallback" > "$slot_dir/grounding"', self.expand)
        self.assertIn('echo "fetch" > "$slot_dir/grounding"', self.expand)
        self.assertIn('grounding.md', self.pulse)
        self.assertIn("- grounding:", self.pulse)

    def test_retention_is_opt_in(self) -> None:
        self.assertIn('RETENTION_DAYS="${PI_PULSE_RETENTION_DAYS:-0}"', self.pulse)

    def test_sensitive_files_are_restricted(self) -> None:
        self.assertIn("umask 077", self.pulse)
        self.assertIn(".env memory/interests.md memory/feedback.jsonl", self.pulse)
        self.assertIn('chmod 600 "$sensitive_file"', self.pulse)

    def test_exact_invocations_are_logged_for_continuous_audit(self) -> None:
        self.assertIn("PI_PULSE_CAPABILITY_LOG", self.pulse)
        self.assertIn('log_capability.py "$label"', self.pulse)
        self.assertIn("log_capability.py expand", self.expand)

    def test_lede_is_rewritten_after_drops_and_before_assembly(self) -> None:
        # 2026-10-27's lede promised three threads after one card dropped:
        # plan writes the theme before expand, so it must be revisited
        # once drops are known and before the brief is assembled.
        drops = self.pulse.index('} > "$LOG_DIR/dropped.md"')
        lede = self.pulse.index("run_pi_retry .tmp/expand/lede.md")
        assemble = self.pulse.index('} > "$PENDING_OUT"')
        audit = self.pulse.index("sources/audit_egress.py")
        self.assertLess(drops, lede)
        self.assertLess(lede, assemble)
        # The lede call must be on the audited record, like every Pi call.
        self.assertLess(lede, audit)
        self.assertIn('--session-dir "$SESSION_DIR/lede"', self.pulse)
        self.assertIn('@"$CARDS_FILE"', self.pulse)
        self.assertIn("--require lede", self.pulse)

    def test_brief_is_published_only_after_audit_passes(self) -> None:
        audit_gate = self.pulse.index('if [[ "$audit_status" != "pass" ]]')
        publish = self.pulse.index('mv "$PENDING_OUT" "$OUT"')
        self.assertLess(audit_gate, publish)
        self.assertNotIn('} > "$OUT"', self.pulse)


class RetentionTests(unittest.TestCase):
    def test_cli_requires_explicit_days(self) -> None:
        result = subprocess.run(
            [sys.executable, str(REPO / "sources" / "prune_history.py"), "--dry-run"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--days", result.stderr)

    def test_only_old_date_shaped_history_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            logs = root / "logs"
            sessions = root / "sessions"
            for path in (
                logs / "2026-01-01-0500",
                logs / "2026-08-07-0500",
                logs / "keep-me",
                sessions / "2026-01-02-0500",
                sessions / "suggest" / "2026-01-03-0500",
                sessions / "interview" / "2026-08-07-0500",
            ):
                path.mkdir(parents=True)
                (path / "evidence.txt").write_text("keep or prune")
            removed = prune_history.prune(
                logs,
                sessions,
                days=30,
                now=datetime(2026, 8, 8, 12, 0),
                dry_run=False,
            )
            self.assertEqual(len(removed), 3)
            self.assertFalse((logs / "2026-01-01-0500").exists())
            self.assertFalse((sessions / "2026-01-02-0500").exists())
            self.assertFalse((sessions / "suggest" / "2026-01-03-0500").exists())
            self.assertTrue((logs / "2026-08-07-0500").is_dir())
            self.assertTrue((logs / "keep-me").is_dir())
            self.assertTrue((sessions / "interview" / "2026-08-07-0500").is_dir())

    def test_explicit_exclusion_preserves_an_old_current_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp) / "logs"
            sessions = Path(temp) / "sessions"
            current = logs / "2020-01-01-0500"
            current.mkdir(parents=True)
            removed = prune_history.prune(
                logs,
                sessions,
                days=30,
                now=datetime(2026, 8, 8, 12, 0),
                dry_run=False,
                exclude=frozenset({current.name}),
            )
            self.assertEqual(removed, [])
            self.assertTrue(current.is_dir())


class CapabilityEvidenceTests(unittest.TestCase):
    def test_cli_records_expand_slot_through_real_argv(self) -> None:
        # Regression: argparse.REMAINDER matches positionals greedily, so
        # `expand --slot NN -- pi ...` would swallow `--slot NN` into the
        # command and record slot=None, which the egress audit rejects.
        # Exercise the actual CLI, not just the parser helpers.
        with tempfile.TemporaryDirectory() as d:
            log_path = Path(d) / "capabilities.jsonl"
            env = dict(os.environ, PI_PULSE_CAPABILITY_LOG=str(log_path))
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "sources" / "log_capability.py"),
                    "expand",
                    "--slot",
                    "03",
                    "--",
                    "env",
                    "-u",
                    "BRAVE_API_KEY",
                    "pi",
                    "-p",
                    "prompt",
                    "--no-tools",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            record = json.loads(log_path.read_text())
            self.assertEqual(record["stage"], "expand")
            self.assertEqual(record["slot"], "03")
            self.assertTrue(record["no_tools"])

    def test_every_run_pi_retry_label_is_an_accepted_stage(self) -> None:
        # Regression: the weekly profile update called run_pi_retry with the
        # label "suggest", which log_capability rejected, so the stage failed
        # before its pi call on 2026-11-15. Every label must be accepted by
        # the logger and known to the audit.
        pulse = (REPO / "pulse.sh").read_text()
        labels = set(re.findall(r'run_pi_retry\s+\S+\s+\S+\s+([a-z]+)\s+--', pulse))
        self.assertIn("suggest", labels)
        self.assertIn("distill", labels)
        for label in sorted(labels):
            self.assertIn(label, log_capability.STAGES)
            self.assertIn(label, audit_egress.EXPECTED_TOOLS)

    def test_cli_accepts_the_suggest_stage(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            log_path = Path(d) / "capabilities.jsonl"
            env = dict(os.environ, PI_PULSE_CAPABILITY_LOG=str(log_path))
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "sources" / "log_capability.py"),
                    "suggest",
                    "--",
                    "env", "-u", "BRAVE_API_KEY", "pi", "-p", "prompt",
                    "--provider", "p", "--model", "m",
                    "--no-tools", "--no-context-files", "--no-extensions", "--no-skills",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            record = json.loads(log_path.read_text())
            self.assertEqual(record["stage"], "suggest")
            # Optional, but sealed when present -- a re-audit must accept it.
            self.assertEqual(
                [v for v in audit_egress.audit_capabilities([record], {}) if "suggest" in v],
                [],
            )

    def test_command_parser_records_flags_but_not_prompt_text(self) -> None:
        evidence = log_capability.parse_pi_command(
            [
                "env",
                "-u",
                "BRAVE_API_KEY",
                "pi",
                "-p",
                "private prompt text",
                "--provider",
                "test-provider",
                "--model",
                "test-model",
                "--no-tools",
                "--no-context-files",
                "--no-extensions",
                "--no-skills",
            ]
        )
        self.assertTrue(evidence["no_tools"])
        self.assertEqual(evidence["provider"], "test-provider")
        self.assertNotIn("private prompt text", json.dumps(evidence))

    def test_audit_requires_exact_stage_capabilities(self) -> None:
        common = {
            "no_context_files": True,
            "no_extensions": True,
            "no_skills": True,
            "provider": "test",
            "model": "model",
        }
        records = [
            {
                **common,
                "_line": 1,
                "stage": "distill",
                "slot": None,
                "no_tools": True,
                "no_builtin_tools": False,
                "tools": [],
                "extensions": [],
                "skills": [],
            },
            {
                **common,
                "_line": 2,
                "stage": "scout",
                "slot": None,
                "no_tools": False,
                "no_builtin_tools": True,
                "tools": ["search", "fetch"],
                "extensions": [str(REPO / "sources" / "brave-guard" / "scout.ts")],
                "skills": [],
            },
            {
                **common,
                "_line": 3,
                "stage": "plan",
                "slot": None,
                "no_tools": True,
                "no_builtin_tools": False,
                "tools": [],
                "extensions": [],
                "skills": [],
            },
            {
                **common,
                "_line": 4,
                "stage": "expand",
                "slot": "01",
                "no_tools": True,
                "no_builtin_tools": False,
                "tools": [],
                "extensions": [],
                "skills": [],
            },
        ]
        self.assertEqual(
            audit_egress.audit_capabilities(records, {"01": "https://example.com"}),
            [],
        )
        # The lede rewrite runs only on drop days: optional, but sealed when present.
        lede = {
            **common,
            "_line": 5,
            "stage": "lede",
            "slot": None,
            "no_tools": True,
            "no_builtin_tools": False,
            "tools": [],
            "extensions": [],
            "skills": [],
        }
        self.assertEqual(
            audit_egress.audit_capabilities(records + [lede], {"01": "https://example.com"}),
            [],
        )
        violations = audit_egress.audit_capabilities(
            records + [{**lede, "no_tools": False, "tools": ["fetch"]}],
            {"01": "https://example.com"},
        )
        self.assertTrue(any("lede lacks --no-tools" in item for item in violations))
        records[2]["no_tools"] = False
        violations = audit_egress.audit_capabilities(
            records, {"01": "https://example.com"}
        )
        self.assertTrue(any("plan lacks --no-tools" in item for item in violations))


class AuditTests(unittest.TestCase):
    def make_session(self, root: Path, stage: str, tools: list[tuple[str, dict]]) -> None:
        stage_dir = root / stage
        stage_dir.mkdir(parents=True, exist_ok=True)
        entries = [
            {"type": "session", "id": f"{stage}-session"},
            {"type": "model_change", "provider": "test", "modelId": "model"},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "toolCall", "name": name, "arguments": args}
                        for name, args in tools
                    ],
                },
            },
        ]
        (stage_dir / "session.jsonl").write_text(
            "".join(json.dumps(entry) + "\n" for entry in entries)
        )

    def test_exact_github_url_mapping(self) -> None:
        for path, endpoint in [
            ("/issues/6325", "/issues/6325"),
            ("/pull/7", "/pulls/7"),
            ("/releases/tag/v1.2", "/releases/tags/v1.2"),
            ("", "/readme"),
            ("/blob/main/docs/README.md", "/contents/docs/README.md?ref=main"),
        ]:
            reader = "https://github.com/org/repo" + path
            target = "https://api.github.com/repos/org/repo" + endpoint
            item = {
                "stage": "expand", "event": "attempt", "kind": "fetch", "slot": "01",
                "reader_url": reader, "requested_url": target, "url": target,
                "host": "api.github.com", "redirect_hop": 0, "method": "GET",
            }
            manifest = {"01": reader}
            self.assertEqual(audit_egress.audit_entries([item], manifest), [])
            for bad in [dict(item, url=target + "/other"), dict(item, requested_url=target + "?x"),
                        dict(item, reader_url=reader + "/"), dict(item, method="POST"),
                        dict(item, redirect_hop=1), dict(item, host="github.com")]:
                self.assertTrue(audit_egress.audit_entries([item, bad], manifest))
            del item["reader_url"]
            self.assertTrue(audit_egress.audit_entries([item], manifest))

        for path in ["/blob/main/../key", "/issues/1?x", "/pull/1/other", "/blob/main/a%2fb"]:
            self.assertIsNone(audit_egress.github_api_url("https://github.com/org/repo" + path))

    def test_clean_synthetic_run_passes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sessions_root = root / "sessions"
            self.make_session(sessions_root, "distill", [])
            self.make_session(sessions_root, "scout", [("search", {"query": "public topic"})])
            self.make_session(sessions_root, "plan", [])
            self.make_session(sessions_root, "expand", [])
            sessions = audit_egress.load_sessions(sessions_root)
            long_public_path = "a" * 90
            committed = f"https://example.com/{long_public_path}"
            entries = [
                {
                    "event": "attempt",
                    "stage": "scout",
                    "kind": "search",
                    "query": "public topic",
                    "query_length": 12,
                    "requested_url": "https://api.search.brave.com/res/v1/web/search?q=public+topic",
                    "url": "https://api.search.brave.com/res/v1/web/search?q=public+topic",
                    "host": "api.search.brave.com",
                    "redirect_hop": 0,
                    "_line": 1,
                },
                {
                    "event": "attempt",
                    "stage": "expand",
                    "slot": "01",
                    "kind": "fetch",
                    "query": None,
                    "requested_url": committed,
                    "url": committed,
                    "host": "example.com",
                    "redirect_hop": 0,
                    "_line": 2,
                },
            ]
            violations = audit_egress.audit_sessions(sessions)
            violations.extend(
                audit_egress.audit_entries(entries, {"01": committed})
            )
            self.assertEqual(violations, [])

    def test_forbidden_tool_and_private_query_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_session(root, "distill", [("bash", {"command": "env"})])
            self.make_session(root, "scout", [("search", {"query": "david@example.com"})])
            self.make_session(root, "plan", [])
            violations = audit_egress.audit_sessions(audit_egress.load_sessions(root))
            self.assertTrue(any("forbidden tool" in item for item in violations))
            self.assertTrue(any("private marker" in item for item in violations))

    def test_network_entry_from_sealed_stage_is_reported(self) -> None:
        entries = [
            {
                "event": "attempt",
                "stage": "plan",
                "kind": "fetch",
                "requested_url": "https://example.com/",
                "url": "https://example.com/",
                "host": "example.com",
                "redirect_hop": 0,
                "_line": 1,
            }
        ]
        violations = audit_egress.audit_entries(entries, {})
        self.assertTrue(any("forbidden/unknown stage" in item for item in violations))
