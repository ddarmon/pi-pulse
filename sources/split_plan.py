#!/usr/bin/env python3
"""Split .tmp/plan.md into per-slot files for parallel expand.

Writes:
  <out_dir>/theme.md   -- `# Pulse <label>` heading + the plan's
                          `Today's theme:` lede paragraph. The label
                          is derived from the RUN_ID env var: if RUN_ID
                          is `YYYY-MM-DD-HHMM`, the label is
                          `YYYY-MM-DD HH:MM`; otherwise the label is
                          the plan's own date.
  <out_dir>/NN/slot.md -- one directory per planned card, containing
                          that card's full plan block (`## Card N
                          (tag)` heading + dash-prefixed fields).

Emits a newline-separated manifest on stdout:
  NN<TAB>tag<TAB>source-url

where NN is the zero-padded slot id, tag is the card category
(`tracked`, `adjacent`, `bridge`, or `follow-up of STEM`), and source-url
is the URL resolved from the filtered sheet by signal ID. Carrying the URL in
the manifest keeps the expand shell from re-parsing model-authored markdown.
The pipeline iterates this manifest to launch per-slot pi sessions.

Each slot selects one signal. Resolve its source in code, reject any
conflicting copied URL or title, and log rejected slots on stderr.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from pathlib import Path

from append_seen import normalize
from filter_signals import block_url, split_sheet
from privacy import find_private_markers, redact_text
from url_policy import UrlPolicyError, validate_public_url

CARD_RE = re.compile(r"^## Card (\d+) \((.+)\)\s*$")
PLAN_DATE_RE = re.compile(r"^# Plan (\d{4}-\d{2}-\d{2})\s*$")
THEME_RE = re.compile(r"^\*\*Today's theme:\*\*\s*(.+)$")
RUN_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:-(\d{2})(\d{2}))?$")
FIELD_RE = re.compile(r"^\s*-\s*\*\*(Signal|Source URL|Topic|Title):\*\*\s*(.*?)\s*$")
TITLE_RE = re.compile(r"^\s*-\s*title:\s*(.+?)\s*$")
TAG_RE = re.compile(r"tracked|adjacent|bridge|follow-up of [0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]{4})?")


def signal_index(path: Path) -> dict[str, tuple[str, str]]:
    _, blocks = split_sheet(path.read_text(errors="replace"))
    counts = Counter(key for key, _ in blocks)
    index = {}
    for key, lines in blocks:
        url = block_url(lines)
        titles = [m[1] for line in lines if (m := TITLE_RE.match(line))]
        if counts[key] == 1 and re.fullmatch(r"S[0-9]+", key) and url and len(titles) <= 1:
            index[key] = (url, titles[0] if titles else "")
    return index


def resolve_slot(body: list[str], signals: dict[str, tuple[str, str]]) -> str:
    """Insert canonical source fields. Older plans sometimes paraphrase the topic."""
    fields = {}
    for line in body:
        match = FIELD_RE.match(line)
        if match:
            key, value = match.groups()
            if key in fields or not value:
                raise ValueError(f"duplicate or empty {key}")
            fields[key] = value
    signal = fields.get("Signal", "")
    if signal not in signals:
        raise ValueError("missing, unknown or ambiguous Signal")
    url, title = signals[signal]
    if fields.get("Source URL", url) != url:
        raise ValueError("Signal and Source URL mismatch")
    if "Title" in fields and fields["Title"] != title:
        raise ValueError("Signal and Title mismatch")
    topic = fields.get("Topic")
    if topic and topic != title:
        if "Source URL" not in fields or any(topic == other for _, other in signals.values()):
            raise ValueError("Signal and Topic mismatch")
    if "Source URL" not in fields:
        body.insert(1, f"- **Source URL:** {url}")
    if title:
        label = "Source title" if topic else "Topic"
        body.insert(1, f"- **{label}:** {title}")
    return url


def pulse_label(plan_date: str) -> str:
    """Build the `# Pulse <label>` heading text from RUN_ID, if set.

    Falls back to the plan's own date when RUN_ID is missing or
    doesn't match the expected shape.
    """
    run_id = os.environ.get("RUN_ID", "")
    m = RUN_ID_RE.match(run_id)
    if not m:
        return plan_date
    date_part, hh, mm = m.group(1), m.group(2), m.group(3)
    if hh is None or mm is None:
        return date_part
    return f"{date_part} {hh}:{mm}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("plan", type=Path, help="Path to .tmp/plan.md")
    ap.add_argument("out_dir", type=Path, help="Output directory (e.g. .tmp/expand)")
    ap.add_argument(
        "--signals",
        type=Path,
        required=True,
        help="Filtered signal sheet (.tmp/signals.md)",
    )
    args = ap.parse_args()

    text = args.plan.read_text(errors="replace")
    args.out_dir.mkdir(parents=True, exist_ok=True)

    plan_date = ""
    theme = ""
    for line in text.splitlines():
        m = PLAN_DATE_RE.match(line)
        if m:
            plan_date = m.group(1)
            continue
        m = THEME_RE.match(line)
        if m:
            theme = m.group(1).strip()
            break

    if not plan_date:
        print("ERROR: no `# Plan YYYY-MM-DD` heading in plan", file=sys.stderr)
        return 1
    if not theme:
        print("WARN: no `**Today's theme:**` line in plan", file=sys.stderr)

    theme_lines = [f"# Pulse {pulse_label(plan_date)}", ""]
    if theme:
        theme_lines.append(theme)
        theme_lines.append("")
    (args.out_dir / "theme.md").write_text("\n".join(theme_lines))

    slots: list[tuple[str, str, list[str]]] = []
    current_id: str | None = None
    current_tag: str | None = None
    current_body: list[str] = []

    for line in text.splitlines():
        m = CARD_RE.match(line)
        if m:
            if current_id is not None and current_tag is not None:
                slots.append((current_id, current_tag, current_body))
            current_id = (m.group(1).lstrip("0") or "0").zfill(2)
            current_tag = m.group(2).strip()
            current_body = [line]
        elif current_id is not None:
            current_body.append(line)

    if current_id is not None and current_tag is not None:
        slots.append((current_id, current_tag, current_body))

    if not slots:
        print("ERROR: no `## Card N (tag)` blocks found in plan", file=sys.stderr)
        return 1

    signals = signal_index(args.signals)
    slot_counts = Counter(key for key, _, _ in slots)
    chosen: set[str] = set()
    written = 0
    for slot_id, tag, body in slots:
        if not TAG_RE.fullmatch(tag):
            print(f"DROPPED slot={slot_id} reason=invalid tag", file=sys.stderr)
            continue
        try:
            if slot_counts[slot_id] > 1 or not re.fullmatch(r"[0-9]{2}", slot_id) or slot_id == "00":
                raise ValueError("duplicate or invalid slot")
            url = resolve_slot(body, signals)
        except ValueError as exc:
            print(f"DROPPED slot={slot_id} tag={tag} reason={exc}", file=sys.stderr)
            continue
        try:
            validate_public_url(url)
        except UrlPolicyError as exc:
            print(
                f"DROPPED slot={slot_id} tag={tag} "
                f"reason=invalid Source URL ({exc})",
                file=sys.stderr,
            )
            continue
        private_markers = find_private_markers(url)
        if private_markers:
            print(
                f"DROPPED slot={slot_id} tag={tag} "
                f"reason=private marker in Source URL ({','.join(private_markers)})",
                file=sys.stderr,
            )
            continue
        if normalize(url) in chosen:
            print(f"DROPPED slot={slot_id} tag={tag} reason=duplicate source", file=sys.stderr)
            continue
        chosen.add(normalize(url))
        slot_dir = args.out_dir / slot_id
        slot_dir.mkdir(parents=True, exist_ok=True)
        trimmed = "\n".join(body).rstrip() + "\n"
        # The plan is sealed, but its rationale can echo private strings from
        # the raw memo. Scrub the slot itself before it enters web-derived
        # expand context; the verified URL travels separately in the manifest.
        scrubbed, redactions = redact_text(trimmed)
        if redactions:
            detail = ",".join(f"{key}={value}" for key, value in sorted(redactions.items()))
            print(f"# split_plan: slot={slot_id} redacted {detail}", file=sys.stderr)
        (slot_dir / "slot.md").write_text(scrubbed)
        sys.stdout.write(f"{slot_id}\t{tag}\t{url}\n")
        written += 1

    print(
        f"# split_plan: {written} of {len(slots)} slots written to {args.out_dir}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
