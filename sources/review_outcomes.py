"""Print a read-only Markdown comparison of delivered scout pilot briefs."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from ingest_feedback import parse_feedback_file
from source_failures import COOLDOWN_DAYS, classify


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def outcome(entry, delivered, cutoff):
    """Reconstruct only marks supported by the two recorded timestamps."""
    if entry is None:
        return "unknown"
    first = timestamp(entry.get("first_rated_at"))
    last = timestamp(entry.get("last_edited_at"))
    if not first:
        if entry["mark"] or "first_rated_at" in entry or (last and last > cutoff):
            return "unknown"
        return "pending"
    if first < delivered:
        return "unknown"
    if first > cutoff:
        return "pending"
    if not last or last < first or last > cutoff:
        return "unknown"
    return entry["mark"] or "pending"


def read_record(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def report(root: Path, now: datetime, age_days=7, since=date.min, until=date.max):
    groups = {"Assigned": Counter(), "Control": Counter()}
    seconds = defaultdict(list)
    mature_days = defaultdict(set)
    excellent_days = defaultdict(set)
    run_groups = {}
    skipped = 0
    for path in sorted((root / "logs").glob("*/scout-feedback.json")):
        run = path.parent.name
        try:
            day = date.fromisoformat(run[:10])
        except ValueError:
            continue
        pilot = read_record(path)
        if not since <= day <= until or pilot.get("mode") != "pilot":
            continue
        delivery = read_record(path.parent / "delivered.json")
        cards = delivery.get("cards")
        delivered = timestamp(delivery.get("delivered_at"))
        if (not isinstance(pilot.get("assigned"), bool) or not delivered
                or not isinstance(cards, list)
                or any(not isinstance(c, dict) or c.get("card") != i
                       for i, c in enumerate(cards, 1))):
            skipped += 1
            continue
        arm = "Assigned" if pilot["assigned"] else "Control"
        stats = groups[arm]
        run_groups[run] = stats
        stats["delivered"] += 1
        try:
            elapsed = int((path.parent / "delivery-seconds.txt").read_text())
            if elapsed >= 0:
                seconds[arm].append(elapsed)
        except (OSError, ValueError):
            pass
        cutoff = delivered + timedelta(days=age_days)
        if now < cutoff:
            continue
        stats["mature"] += 1
        mature_days[arm].add(day)
        try:
            _, entries = parse_feedback_file((root / "out" / f"{run}.feedback.md").read_text())
        except (OSError, ValueError):
            entries = []
        by_number = {e["num"]: e for e in entries}
        if len(by_number) != len(entries):
            by_number = {}
        declaration = pilot.get("scout_declared")
        ids = declaration.get("retained_ids") if isinstance(declaration, dict) else None
        if pilot["assigned"] and pilot.get("seed"):
            stats["seed"] += 1
            if not isinstance(ids, list) or any(not c.get("signal") for c in cards):
                stats["undeclared"] += 1
                ids = []
        else:
            ids = []
        for card in cards:
            result = outcome(by_number.get(card["card"]), delivered, cutoff)
            if result == "++":
                excellent_days[arm].add(day)
            stats["all", result] += 1
            if card.get("signal") in ids:
                stats["picks", result] += 1

    ledger = root / "memory" / "unfetchable_urls.jsonl"
    malformed = 0
    if ledger.is_file():
        for line in ledger.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
                stats = run_groups.get(row.get("run_id"))
                if stats is not None:
                    category = row.get("category")
                    if category not in COOLDOWN_DAYS:
                        category = classify(row.get("reason", ""), row.get("status"), legacy=True)
                    stats["failure", category] += 1
            except (ValueError, AttributeError, TypeError):
                malformed += 1

    window = "All run dates" if (since, until) == (date.min, date.max) else (
        f"Run dates from {since if since != date.min else 'the beginning'} "
        f"through {until if until != date.max else 'today'}"
    )
    lines = [
        f"# Scout pilot at {age_days} days after delivery",
        "",
        f"{window}. As of {now.isoformat(timespec='seconds')}.",
        "Pilot mode only, including assignments without a seed.",
        f"Skipped {skipped} pilot runs with incomplete assignment or delivery records.",
        "",
        "| Arm | Delivered | Too recent | Days with excellent / mature days | Positive per mature brief | Median delivery seconds (count) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm, stats in groups.items():
        mature = stats["mature"]
        days = len(mature_days[arm])
        excellent = len(excellent_days[arm])
        positive = stats["all", "++"] + stats["all", "+"]
        rate = f"{positive / mature:.2f}" if mature else "—"
        times = seconds[arm]
        timing = f"{median(times):g} ({len(times)})" if times else "—"
        lines.append(f"| {arm} | {stats['delivered']} | {stats['delivered'] - mature} | "
                     f"{excellent}/{days} | {rate} | {timing} |")
    lines += [
        "",
        "| Mature cards | Cards | Excellent | Useful | Neutral | Negative | Pending | Unknown |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    assigned = groups["Assigned"]
    for label, stats, scope in [("Assigned", assigned, "all"), ("Control", groups["Control"], "all"),
                                ("Declared picks within assigned", assigned, "picks")]:
        counts = [stats[scope, key] for key in ("++", "+", "=", "-", "--", "pending", "unknown")]
        counts[3:5] = [sum(counts[3:5])]
        lines.append(f"| {label} | {sum(counts)} | " + " | ".join(map(str, counts)) + " |")
    lines += [
        "",
        f"Of {assigned['seed']} mature seeded briefs, {assigned['undeclared']} lack usable attribution. "
        "Picks match declared retained signals to delivered cards.",
        "Pending includes first ratings after the cutoff. Missing records, uncertain times and later edits "
        "are unknown. Excellent days and positives count confirmed marks only.",
        "",
        "## Recorded failures across all pilot deliveries",
        "",
    ]
    if ledger.is_file():
        lines += ["| Category | Assigned | Control |", "|---|---:|---:|"]
        for category in COOLDOWN_DAYS:
            lines.append(f"| {category} | {assigned['failure', category]} | "
                         f"{groups['Control']['failure', category]} |")
        if malformed:
            lines.append(f"Skipped {malformed} malformed ledger rows.")
    else:
        lines.append("Source failure ledger unavailable.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=date.fromisoformat, default=date.min)
    parser.add_argument("--until", type=date.fromisoformat, default=date.max)
    parser.add_argument("--age-days", type=int, default=7)
    args = parser.parse_args()
    if args.age_days < 1 or args.since > args.until:
        parser.error("age must be positive and --since cannot follow --until")
    print(report(Path.cwd(), datetime.now(timezone.utc), args.age_days, args.since, args.until))


if __name__ == "__main__":
    main()
