"""Condense coding-agent sessions for the distill stage.

A head-and-tail cut of a transcript keeps the opening prompt and the last
answer but loses most of what the reader typed in between, and long agent
runs make that worse. These helpers keep the reader's own turns plus the
final answer, at one of three detail levels, and fit a whole bundle into a
byte budget by shortening the oldest sessions first.

They also draw one answer per sesh-panel conversation, so a question fanned
out to several agents counts once.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

# (min chars per turn, max chars per turn, chars shared by all turns,
#  most turns kept, chars of the final answer)
LEVELS = (
    (200, 700, 5000, 40, 2000),  # full
    (120, 400, 2500, 20, 800),   # short
    (100, 160, 600, 4, 300),     # brief
)
OMIT = len(LEVELS)
STORED_TURN = 2000
AGENT_TURN = 160  # another agent's prompt is context, not the reader's words
TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
PANEL_WORK = re.compile(r"/sesh-panel/work/([^/]+)(?:/([^/]+))?")

# User-role records a harness wrote, not the reader.
MACHINE_TURN = re.compile(
    r"\s*(?:<(?:task-notification|system-reminder|local-command|command-|bash-|agent-message|"
    r"turn_aborted|environment_context|user_instructions|teammate|cross-session)"
    r"|\[Request interrupted|This session is being continued from)")
QUESTION_REPLY = re.compile(
    r"\s*<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>\s*(.*)", re.S)


# Pi expands a skill the reader invokes into its full text.
SKILL = re.compile(r'\s*<skill name="([^"]+)"[^>]*>.*</skill>\s*', re.S)


def is_temporary(path: str) -> bool:
    return (path.rstrip("/") + "/").startswith(TEMP_ROOTS)


def cut(text: str, limit: int) -> str:
    text = re.sub(r"\s*\n\s*\n\s*", "\n\n", text.strip())
    if len(text) <= limit:
        return text
    tail = limit // 3
    return f"{text[:limit - tail].rstrip()} [...] {text[-tail:].lstrip()}"


def reader_turn(text: str) -> str | None:
    """Return what the reader said, or None for a machine-written turn."""
    if not text.strip() or MACHINE_TURN.match(text):
        return None
    skill = SKILL.match(text)
    if skill:
        return f"/{skill[1]} {text[skill.end():]}".strip()
    reply = QUESTION_REPLY.match(text)
    if not reply:
        return text.strip()
    try:
        pairs = [f"(asked: {cut(str(r['question']), 300)}) {r['answer']}" for r in json.loads(reply[1])]
    except (ValueError, KeyError, TypeError):
        return text.strip()
    return "\n".join(pairs + ([reply[2]] if reply[2] else []))


def condense(messages) -> dict:
    """Reduce (role, text, timestamp) triples to reader turns and one answer."""
    turns, answer, size = [], "", 0
    for role, text, stamp in messages:
        text = text or ""
        size += len(text)
        if role == "user":
            said = reader_turn(text)
            if said:
                when = local_time(stamp)
                turns.append([local_day(stamp), cut(said, STORED_TURN), when.isoformat() if when else ""])
        elif role == "assistant" and text.strip():
            answer = text
    return {"size": size, "turns": turns, "answer": cut(answer, LEVELS[0][4]),
            "answer_id": fingerprint(answer)}


def fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def local_time(stamp) -> datetime | None:
    if not stamp:
        return None
    if not isinstance(stamp, datetime):
        try:
            stamp = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return None
    return stamp.astimezone()


def local_day(stamp) -> str:
    when = local_time(stamp)
    return when.date().isoformat() if when else ""


def render(entry: dict, level: int) -> str:
    """Render one entry. Dates appear on a turn only when the day changes.

    A turn is [date, text, ...]. entry["sent"] holds the indexes of turns
    another agent sent. They are labeled, kept short, and given up first when
    a session has too many turns.
    """
    if level >= OMIT:
        return ""
    low, high, shared, keep, answer_chars = LEVELS[level]
    lines = [entry["header"]]
    turns = [(t[0], t[1], i in entry.get("sent", ())) for i, t in enumerate(entry["turns"])]
    said = sum(not sent for _, _, sent in turns)
    if len(turns) > keep and said < len(turns):
        room = max(keep - said, 0)
        dropped = [i for i, t in enumerate(turns) if t[2]][:len(turns) - said - room]
        lines.append(f"- [{len(dropped)} prompts from other agents omitted]")
        turns = [t for i, t in enumerate(turns) if i not in set(dropped)]
    each = max(low, min(high, shared // max(min(said, keep), 1)))
    first = max(1, keep // 4)
    day = None
    for i, (date, text, sent) in enumerate(turns):
        if len(turns) > keep and first <= i < len(turns) - (keep - first):
            if i == first:
                lines.append(f"- [{len(turns) - keep} turns omitted]")
            continue
        stamp = f"[{date}] " if date and date != day else ""
        lines.append(f"- {stamp}{'(from another agent) ' if sent else ''}"
                     f"{cut(text, min(each, AGENT_TURN) if sent else each)}")
        day = date
    if not entry["turns"]:
        lines.append("- (no reader turns)")
    for label, text in entry["answers"]:
        if text:
            lines.append(f"\n{label}: {cut(text, answer_chars)}")
    return "\n".join(lines) + "\n"


def fit(entries: list[dict], budget: int) -> list[int]:
    """Choose a detail level per entry, oldest losing detail first.

    entries carry `when` (sortable) and `recent`. Everything starts at full
    detail: shortening by age alone lost week-long threads while most of the
    budget sat unused. Older entries shrink to the briefest level before any
    recent one is shortened, and entries are omitted only when every entry at
    its briefest is still too much. Sessions holding only other agents'
    prompts are the first shortened and the first left out. 0 = no budget.
    """
    levels = [0] * len(entries)
    if budget <= 0:
        return levels
    size = [len(render(e, lv).encode()) + 1 for e, lv in zip(entries, levels)]
    total = sum(size)
    oldest = sorted(range(len(entries)), key=lambda i: entries[i]["when"])
    unattended = [i for i in oldest if entries[i]["turns"]
                  and len(entries[i].get("sent", ())) == len(entries[i]["turns"])]
    older = [i for i in oldest if not entries[i]["recent"]]
    recent = [i for i in oldest if entries[i]["recent"]]
    for group, level in ((unattended, 1), (unattended, 2), (older, 1), (older, 2), (recent, 1), (recent, 2),
                         (unattended, OMIT), (older, OMIT), (recent, OMIT)):
        for i in group:
            if total <= budget:
                return levels
            new = len(render(entries[i], level).encode()) + 1 if level < OMIT else 0
            if new < size[i]:
                total += new - size[i]
                size[i], levels[i] = new, level
    return levels


def load_panels(directory: Path | None) -> list[dict]:
    """Read sesh-panel conversations, skipping files of an unknown shape."""
    panels = []
    for path in sorted(directory.glob("*.json")) if directory and directory.is_dir() else []:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            rounds = [{"id": str(r["id"]), "question": str(r["question"]), "time": float(r["time"]),
                       "answers": {k: v["text"] for k, v in r["answers"].items()
                                   if v.get("status") == "ready" and (v.get("text") or "").strip()}}
                      for r in doc["rounds"]]
            if rounds:
                panels.append({"id": str(doc["id"]), "native": doc.get("native"), "rounds": rounds,
                               "sessions": {k: v for k, v in doc["sessions"].items() if v}})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return panels


def draw(seed: str, answered, peers) -> tuple[str, float] | None:
    """Pick one peer with equal probability, fixed by the seed.

    Hashing instead of random() keeps the draw the same on reruns and on each
    day the panel stays in the window. Participants outside `peers` are a
    fallback for a round no peer answered.
    """
    pool = sorted(set(answered) & set(peers)) or sorted(answered)
    if not pool:
        return None
    index = int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big") % len(pool)
    return pool[index], 1 / len(pool)
