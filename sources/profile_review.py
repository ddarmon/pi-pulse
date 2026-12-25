#!/usr/bin/env python3
"""Write a read-only inventory of current bullet wording and dated evidence."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from apply_updates import CITATION, avoid_range, bullet_blocks, norm


def interests(text: str) -> list[str]:
    lines = text.splitlines()
    start, end = avoid_range(lines) or (0, 0)
    return [b["text"] for b in bullet_blocks(lines) if not start <= b["start"] < end]


def dated_files(folder: Path, suffix: str, today: date):
    for path in sorted(folder.glob(f"*{suffix}"), reverse=True):
        try:
            day = date.fromisoformat(path.name[:10])
        except ValueError:
            continue
        if day <= today:
            yield day, path


def render(profile: Path, history: Path, reports: Path, today: date) -> str:
    current = interests(profile.read_text())
    since = dict.fromkeys(current, today)
    continuous = set(current)
    absent = {}
    for day, path in dated_files(history, ".md", today):
        recorded = set(interests(path.read_text()))
        for text in continuous - recorded:
            absent[text] = day
        continuous.intersection_update(recorded)
        for text in continuous:
            since[text] = day

    # Reports predate activity tags. Never interpret legacy memo dates as activity.
    changes = {}
    skipped = 0
    for day, path in dated_files(reports, ".json", today):
        try:
            report = json.loads(path.read_text())
        except (ValueError, OSError):
            skipped += 1
            continue
        if not isinstance(report, dict) or not isinstance(report.get("applied"), list):
            skipped += 1
            continue
        for item in reversed(report["applied"]):
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue
            text = norm(item.get("text", ""))
            if day < absent.get(text, date.min):
                continue
            if item.get("type") in ("ADD", "EDIT") and text in since and text not in changes:
                changes[text] = (day, CITATION.findall(str(item.get("evidence", ""))))
                since[text] = min(since[text], day)

    lines = [
        f"# Profile review for {today}", "",
        "Oldest wording first. Check whether each focus still fits and whether changing",
        "implementation details belong in daily memos. Keep enduring interests even",
        "during quiet periods. This report makes no changes and excludes Avoid.", "",
        "Dates track matching wording in consecutive saved snapshots and weekly changes.",
        "Evidence dates come only from the latest matching applied proposal. They do",
        "not establish when you last worked on a topic. Missing evidence means unknown.", "",
    ]
    if skipped:
        lines.append(f"Unreadable weekly reports skipped: {skipped}")
    for text in sorted(current, key=since.get):
        lines.extend(["", text])
        if since[text] == today and text not in changes:
            lines.append("    No earlier matching record. Age unknown.")
        else:
            lines.append(f"    Wording observed since {since[text]} ({(today - since[text]).days} days).")
        if text in changes:
            day, refs = changes[text]
            lines.append(f"    Matching weekly change on {day}.")
            for prefix, label in (("A", "Activity"), ("F", "Valued card delivered")):
                dates = sorted({d for key, d in refs if key.startswith(prefix)})
                if dates:
                    lines.append(f"    {label} on {', '.join(dates)}.")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    folder = Path("out/profile")
    review = render(Path("memory/interests.md"), Path("memory/interests-history"), folder, date.today())
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "aging.md.tmp"
    tmp.write_text(review)
    tmp.replace(folder / "aging.md")
