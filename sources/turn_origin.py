"""Find prompts that one agent sent to another.

An agent can type into another agent's terminal, and the receiving session
then records the prompt as if the reader had typed it. No provider's metadata
tells the two apart. The sending agent does leave evidence: a tool call that
sends a prompt and contains the same words, just before the turn arrived.

Calling the reader's own words an agent's is the costly mistake, so the words
alone are not enough. An agent also writes down, quotes and searches for text
that the reader typed or goes on to paste. Only two kinds of call count: a
shell command that sends to an agent, shortly before the turn, and a call
that schedules a prompt, at any time before it. An agent may assemble a
scheduled prompt over several calls, so that call need only hold the opening
words, with the rest in its session's earlier shell calls.
"""

from __future__ import annotations

import re
from datetime import timedelta

RUN = 10          # words in a row that must match
SHORT = 4         # shortest turn worth checking; it must match in full
COVERAGE = 0.9    # share of a turn's words the call must account for
DELIVERY = timedelta(minutes=10)
CLOCK_SLACK = timedelta(seconds=5)

WORD = re.compile(r"[a-z0-9]+")
ESCAPE = re.compile(r"\\(?:[nrt]|u[0-9a-fA-F]{4})")
# A path or URL is many "words" and says nothing about who wrote the turn.
PATH = re.compile(r"(?:https?://|~?/|(?<![\w.-])[\w.-]+/)[^\s\\\"'`<>]*")

SHELLS = {"bash", "shell", "exec", "exec_command", "local_shell", "run_command"}
SEND = re.compile(
    r"\brex\b[^\n;|&]{0,120}?[\s\"']send[\s\"'\\]"
    r"|\bsend-keys\b"
    r"|(?<![\w-])(?:claude|codex|pi|agy)(?![\w./-])[^\n;|&]{0,200}?[\s\"'](?:-p|--print|exec)(?![\w-])")
SCHEDULER = re.compile(r"\bCronCreate\b|automations?_(?:create|update)\b")
SCHEDULE = re.compile(r"automations?_(?:create|update)\s*\(")  # the same, called from a script
STORED = re.compile(r"\bload\(")  # a script reading what an earlier call stored
# A heredoc saved to a file is something the agent wrote down, not a send.
SAVED = re.compile(
    r"\b(?:cat\b(?=[^\n|]*>\s*[^\s&>|])|tee\b)[^\n|;&]*?<<-?\s*[\\\"']*(\w+)[^\n]*\n.*?\n\s*\1\b", re.S)


def words(text: str) -> list[str]:
    return WORD.findall(PATH.sub(" ", ESCAPE.sub(" ", text)).lower())


def command(text: str) -> str:
    """A call's text with line breaks restored and saved heredocs removed."""
    return SAVED.sub(" ", ESCAPE.sub("\n", text))


def delivery(tool: str, text: str) -> str:
    """Say how a call delivers a prompt: "send", "schedule" or "". text: command()."""
    if SCHEDULER.search(tool or ""):
        return "schedule"
    if (tool or "").lower() not in SHELLS:
        return ""
    return "schedule" if SCHEDULE.search(text) else "send" if SEND.search(text) else ""


def runs(said: list[str]) -> set:
    return {tuple(said[i:i + RUN]) for i in range(len(said) - RUN + 1)}


def contains(text: str, sent_runs: set, said: list[str]) -> bool:
    """Whether a call's words account for a turn's.

    A short turn must be a whole quoted argument: the reader may well type
    words that also occur inside a longer prompt.
    """
    if len(said) < RUN:
        gap = "[^a-z0-9]"
        return len(said) >= SHORT and bool(re.search(
            f"[\"'`]{gap}*" + f"{gap}+".join(said) + f"{gap}*[\"'`]", PATH.sub(" ", text).lower()))
    hit = set()
    for i in range(len(said) - RUN + 1):
        if tuple(said[i:i + RUN]) in sent_runs:
            hit.update(range(i, i + RUN))
    return len(hit) >= COVERAGE * len(said)


def agent_sent(turns, calls) -> dict:
    """Map each agent-sent turn's key to the session that sent it.

    turns: (key, session, when, text), every turn that might be the reader's.
    calls: (session, when, tool, text), one per tool call, from any session,
    each session's together and in order.
    """
    turns = [(key, session, when, words(text)) for key, session, when, text in turns if when]
    senders, current, earlier = {}, None, []
    for session, when, tool, text in calls:
        if session != current:
            current, earlier = session, []
        if (tool or "").lower() in SHELLS:
            earlier.append(text)
        text = command(text) if when else ""
        how = delivery(tool, text)
        if not how:
            continue
        near = [t for t in turns if t[1] != session and when <= t[2] + CLOCK_SLACK
                and (how == "schedule" or t[2] - when <= DELIVERY)]
        if not near:
            continue
        sent_runs = runs(words(text))
        if how == "schedule":
            near = [t for t in near if len(t[3]) < RUN or tuple(t[3][:RUN]) in sent_runs]
            if near and STORED.search(text):
                sent_runs = sent_runs.union(*(runs(words(part)) for part in earlier))
        for key, _, _, said in near:
            if contains(text, sent_runs, said) and (key not in senders or when > senders[key][0]):
                senders[key] = (when, session)
    return {key: session for key, (_, session) in senders.items()}
