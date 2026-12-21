#!/usr/bin/env python3
"""Assign a daily scout pilot arm and record declared search outcomes locally."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from build_feedback_digest import load_rows
from build_recent_pulses import clean_title
from filter_signals import split_sheet
from privacy import find_private_markers, redact_text
from scrub_memo import redact_terms
from split_plan import FIELD_RE

QUESTION = "What new evidence tests how this works or where it stops working?"


def public_topic(value: str) -> str:
    # Keep only a single short title. Prefer skipping suspect strings to
    # putting even a partly redacted path or credential in a query.
    if not isinstance(value, str) or not value.isprintable() or len(value) > 180:
        return ""
    text, counts = redact_text(value)
    if redact_terms(text, Path("memory/private_terms.txt"))[1]:
        return ""
    if counts or find_private_markers(text) or re.search(r"://|www\.|[<>]", text, re.I):
        return ""
    return clean_title(text).strip()


def seed(day: date, mode: str, ledger: Path) -> dict:
    if mode not in {"pilot", "on", "off"}:
        raise ValueError("PI_PULSE_SCOUT_FEEDBACK must be pilot, on or off")
    # One reproducible fair coin per delivery date, independent of ledger edits,
    # retry time, machine and Python's randomized string hashing.
    digest = hashlib.sha256(f"scout-feedback-v1:{day}".encode()).digest()
    assigned = mode == "on" or (mode == "pilot" and bool(digest[0] & 1))
    record = {"date": day.isoformat(), "mode": mode, "assigned": assigned, "seed": None}
    if not assigned:
        return record
    try:
        rows = load_rows(ledger, day - timedelta(days=14))
    except (OSError, ValueError, AttributeError, TypeError):
        print("WARN: cannot read feedback ledger, skipping seed", file=sys.stderr)
        record["ledger_error"] = True
        return record
    topics = sorted({
        topic for row in rows
        if row["_delivery"] < day
        and row.get("rating") in (1, 2)
        and (topic := public_topic(row.get("title", "")))
    })
    if topics:
        topic = topics[int.from_bytes(digest[1:9], "big") % len(topics)]
        record["seed"] = {"topic": topic, "question": QUESTION}
    return record


def declaration(header: list[str], field: str) -> str:
    matches = [line.removeprefix(field).strip() for line in header if line.startswith(field)]
    return matches[0] if len(matches) == 1 else ""


def report(raw: str, kept: str) -> dict:
    # The deterministic filter strips the three header fields before planning.
    # Missing declarations remain unknown, distinct from an explicit "none".
    header, blocks = split_sheet(raw)
    counts = Counter(key for key, _ in blocks)
    kept_ids = {key for key, _ in split_sheet(kept)[1]}
    queries = declaration(header, "feedback_queries:")
    signals = declaration(header, "feedback_signals:")
    displaced = public_topic(declaration(header, "feedback_displaced:"))
    result = {"query_ordinals": None, "candidate_ids": None, "retained_ids": None,
              "displaced_interest": displaced if displaced and displaced != "unknown" else None}
    if queries == "none":
        result["query_ordinals"] = []
    elif re.fullmatch(r"[1-9]\d{0,2}(?:, *[1-9]\d{0,2})*", queries):
        result["query_ordinals"] = [int(q) for q in queries.split(",")]
    if signals == "none":
        result.update(candidate_ids=[], retained_ids=[])
    elif re.fullmatch(r"S\d+(?:, *S\d+)*", signals):
        ids = [s.strip() for s in signals.split(",")]
        if len(set(ids)) == len(ids) and all(counts[key] == 1 for key in ids):
            result.update(candidate_ids=ids, retained_ids=[key for key in ids if key in kept_ids])
    return result


def record_delivery(expand: Path, log: Path) -> None:
    """Use actual assembly order. The review number differs from the slot after drops."""
    cards = []
    for line in (expand / "manifest.tsv").read_text().splitlines():
        slot, _, _ = line.split("\t")
        directory = expand / slot
        body = directory / "body.md"
        if not body.exists():
            continue
        text = body.read_text()
        if not text.startswith("## ") or "DROPPED slot=" in text:
            continue
        fields = {}
        for field in (directory / "slot.md").read_text().splitlines():
            match = FIELD_RE.fullmatch(field)
            if match:
                fields[match[1]] = match[2]
        cards.append({"card": len(cards) + 1, "slot": slot, "signal": fields.get("Signal")})
    report = {"delivered_at": datetime.now(timezone.utc).isoformat(), "cards": cards}
    log.write_text(json.dumps(report, indent=2) + "\n")


def pilot_start(log: Path, today: date) -> date:
    """Carry forward the first assignment date, including across normal log pruning."""
    for file in sorted(log.parent.parent.glob("????-??-??*/scout-feedback.json"), reverse=True):
        try:
            data = json.loads(file.read_text())
            start = date.fromisoformat(data["pilot_start"])
            if start <= today:
                return start
        except (KeyError, TypeError, OSError, ValueError):
            continue
    return today


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("seed")
    prepare.add_argument("run_id")
    prepare.add_argument("log", type=Path)
    prepare.add_argument("--ledger", type=Path, default=Path("memory/feedback.jsonl"))
    collect = sub.add_parser("report")
    collect.add_argument("log", type=Path)
    collect.add_argument("raw", type=Path)
    collect.add_argument("kept", type=Path)
    deliver = sub.add_parser("delivered")
    deliver.add_argument("expand", type=Path)
    deliver.add_argument("log", type=Path)
    args = parser.parse_args()
    if args.command == "delivered":
        record_delivery(args.expand, args.log)
        return
    if args.command == "seed":
        day = date.fromisoformat(args.run_id[:10])
        mode = os.environ.get("PI_PULSE_SCOUT_FEEDBACK", "pilot")
        if mode == "pilot":
            start = pilot_start(args.log, day)
            record = seed(day, "pilot" if (day - start).days < 30 else "off", args.ledger)
            record["pilot_start"] = start.isoformat()
        else:
            record = seed(day, mode, args.ledger)
        print(json.dumps(record["seed"], ensure_ascii=False))
    else:
        record = json.loads(args.log.read_text())
        if record["seed"]:
            record["scout_declared"] = report(args.raw.read_text(errors="replace"),
                                               args.kept.read_text(errors="replace"))
        outcome = record.get("scout_declared", {})
        print(f"scout feedback mode={record['mode']} assigned={record['assigned']} "
              f"seed={bool(record['seed'])} declared={outcome.get('candidate_ids')} "
              f"retained={outcome.get('retained_ids')}")
    args.log.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
