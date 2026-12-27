#!/usr/bin/env python3
"""Collect recent sesh sessions for the distill stage.

Uses sesh discovery to find sessions within the last --since N
days, groups them by project path, and emits the reader's own turns
plus the final answer of each (see session_excerpt.py), within a total
byte budget. Provides a view of recent coding work to feed the distill
prompt. Requires `sesh` on $PATH; see
https://github.com/ddarmon/sesh.

By default this reads the sessions on THIS machine, so a brief built on
an always-on host reflects only that host's work. Two options widen it:

--aggregation-root is the general one and is handed straight to sesh,
which reads a directory of mirrored home directories -- one immediate
subdirectory per host, each holding .claude/, .codex/, .pi/agent/ and
.gemini/antigravity-cli/.
Anything producing that shape works: rsync, Syncthing, a mounted
backup, an NFS export.

--archive-root is a convenience adapter for one layout that does not,
an agent archive storing machines/<host>/<tool>/data/. build_shim()
symlinks that into the shape above and is rebuilt every run, so hosts
joining or leaving the archive need no config change.

Either way sesh reports a host per session, exposed on each ### line
and selectable with --host.

`sesh export --batch` (sesh 0.29.0 or later) reads every session in one
run. If sesh is older or fails, the bundle says that session history is
unavailable and a warning is logged, so that the brief still goes out.
Aggregation uses an isolated XDG_CACHE_HOME.

Sessions run in temporary folders are tests and are skipped. With
--panel-dir, a sesh-panel question counts once: the reader's turns come
from the conversation it was asked in, and one participant's answer is
drawn at random.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter


import session_excerpt as excerpt
import turn_origin


# Archive layout -> the mirrored-$HOME layout sesh's aggregation mode wants.
SHIM_LAYOUT = {
    "claude/data": ".claude",
    "codex/data": ".codex",
    "pi/data": ".pi/agent",
    "agy/data": ".gemini/antigravity-cli",
}


def build_shim(archive_root: Path, shim_dir: Path) -> tuple[Path, list[str]]:
    """Adapt the agent-archive layout to the one sesh aggregates over.

    Returns the aggregation root to hand to sesh and the hosts found in
    it. Rebuilt from scratch each run so a host that stops archiving
    stops appearing, and one that starts appears on its own. Callers
    whose sessions are already mirrored per host do not need this --
    they can pass --aggregation-root and skip the adapter entirely.
    """
    machines = archive_root / "machines"
    if not machines.is_dir():
        print(
            f"ERROR: no machines/ directory under archive root {archive_root}. "
            "Expected an agent-archive checkout.",
            file=sys.stderr,
        )
        sys.exit(1)

    if shim_dir.is_symlink() or shim_dir.is_file():
        shim_dir.unlink()
    elif shim_dir.is_dir():
        shutil.rmtree(shim_dir)

    hosts: list[str] = []
    for machine in sorted(machines.iterdir()):
        if not machine.is_dir():
            continue
        linked = False
        for source_rel, home_rel in SHIM_LAYOUT.items():
            source = machine / source_rel
            if not source.is_dir():
                continue
            link = shim_dir / machine.name / home_rel
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(source)
            linked = True
        if linked:
            hosts.append(machine.name)

    if not hosts:
        print(f"ERROR: archive root {archive_root} holds no usable machines.", file=sys.stderr)
        sys.exit(1)
    return shim_dir, hosts


def host_summary(root: Path, found: list[str], wanted: set[str]) -> str:
    scope = ", ".join(sorted(wanted)) if wanted else "all hosts"
    return f"{root} -> {scope} (available: {', '.join(found)})"


def find_sesh(explicit: str | None) -> str:
    if explicit:
        return explicit
    found = shutil.which("sesh")
    if found:
        return found
    print(
        "ERROR: `sesh` not found on PATH. Install from "
        "https://github.com/ddarmon/sesh and ensure it is on $PATH, or "
        "pass --sesh /path/to/sesh.",
        file=sys.stderr,
    )
    sys.exit(1)


BATCH_FORMAT = 1  # what sesh promises about its export lines; see its README


class SeshFailed(Exception):
    """sesh is too old, or failed as a whole."""


def warn_all(text: str, seen: set[str]) -> None:
    """Pass on what sesh says it skipped, once. pulse.sh records a WARN as a gap."""
    for line in text.splitlines():
        if line.strip() and line not in seen:
            seen.add(line)
            print(f"WARN: {line}", file=sys.stderr)


def list_sessions(sesh: list[str], env, warned: set[str]) -> list[dict]:
    # --ungrouped: place_panels() does its own grouping.
    done = subprocess.run([*sesh, "sessions", "--ungrouped"], capture_output=True, text=True, env=env)
    if done.returncode:
        raise SeshFailed(f"sessions: {last_line(done.stderr)}")
    warn_all(done.stderr, warned)
    try:
        return json.loads(done.stdout)
    except ValueError as exc:
        raise SeshFailed(f"sessions: {exc}") from exc


def export(sesh: list[str], rows: list[dict], env, warned: set[str]):
    """Yield one record per stored copy of each session, as sesh prints them."""
    with tempfile.TemporaryFile("w+") as asked, tempfile.TemporaryFile("w+") as errors:
        for row in rows:
            asked.write(json.dumps({k: row.get(k) for k in ("provider", "id", "host")}) + "\n")
        asked.seek(0)
        # Calls without their results, which are most of the text. Sub-agents
        # are kept because they send prompts too.
        with subprocess.Popen([*sesh, "export", "--batch", "--include-tool-calls"], stdin=asked,
                              stdout=subprocess.PIPE, stderr=errors, text=True, env=env) as process:
            for line in process.stdout:
                record = json.loads(line)
                if record.get("format") != BATCH_FORMAT:
                    process.kill()
                    raise SeshFailed(f"export --batch: unknown format {record.get('format')}")
                yield record
        errors.seek(0)
        text = errors.read()
        if process.returncode:
            raise SeshFailed(f"export --batch: {last_line(text)}")
        warn_all(text, warned)


def last_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[-1] if lines else "no message"


def tool_calls(record: dict):
    """Yield (session, time, tool, input) for a session's and its sub-agents' calls."""
    for body in [record["messages"], *(agent["messages"] for agent in record.get("subagents", []))]:
        for message in body:
            if message["content_type"] == "tool_use" and message.get("tool_input"):
                yield (record["id"], excerpt.local_time(message["timestamp"]),
                       message["tool_name"], message["tool_input"])


def mark_agent_turns(entries, calls):
    """Record in each entry which turns another agent sent."""
    turns = [((n, i), entry["id"], excerpt.local_time(turn[2]), turn[1])
             for n, entry in enumerate(entries) for i, turn in enumerate(entry["turns"]) if len(turn) > 2]
    found = turn_origin.agent_sent(turns, calls)
    for (n, i), sender in sorted(found.items()):
        entries[n]["sent"].add(i)
        print(f"# turn origin: {entries[n]['id']} turn {i + 1} sent by {sender}", file=sys.stderr)
    alone = 0
    for entry in entries:
        if entry["turns"] and len(entry["sent"]) == len(entry["turns"]):
            alone += 1
            title, rest = entry["header"].split("\n", 1)
            entry["header"] = f"{title} | run by another agent\n{rest}"
    print(f"# turn origin: {len(found)} of {len(turns)} turns sent by agents, "
          f"{alone} sessions with no reader turns", file=sys.stderr)


def place_panels(recent, sessions, panels, peers, cutoff):
    """Drop participant copies and match each panel to the conversation it was asked in.

    Returns the sessions to keep, panels keyed by their lead session's ID,
    panels to list on their own (asked from the terminal, or whose lead is
    gone), and the number of copies dropped.
    """
    known = {s["id"] for s in sessions}
    leads, standalone, copies = {}, [], set()
    for panel in panels:
        lead = panel["sessions"].get(panel["native"])
        copies.update(sid for sid in panel["sessions"].values() if sid != lead)
        if lead in known:
            leads[lead] = panel
        elif datetime.fromtimestamp(panel["rounds"][-1]["time"], timezone.utc) >= cutoff:
            standalone.append(panel)

    kept, orphans, dropped = [], defaultdict(dict), 0
    for s in recent:
        work = excerpt.PANEL_WORK.search(s.get("project_path") or "")
        if s["id"] in copies:
            dropped += 1
        elif work:  # a participant whose panel file is missing
            orphans[work[1]][work[2] or s["provider"]] = s
            dropped += 1
        else:
            kept.append(s)
    listed = {panel["id"] for panel in panels}
    for panel_id, members in sorted(orphans.items()):
        if panel_id in listed:  # a participant restarted under a new session ID
            continue
        name, probability = excerpt.draw(panel_id, members, peers)
        print(f"# panel {panel_id}: no panel file, kept {name} p={probability:.3f}", file=sys.stderr)
        kept.append(members[name])
        dropped -= 1
    return kept, leads, standalone, dropped


def panel_answer(panel, peers):
    last = panel["rounds"][-1]
    drawn = excerpt.draw(f"{panel['id']}:{last['id']}", last["answers"], peers)
    if drawn is None:
        return None
    name, probability = drawn
    print(f"# panel {panel['id']}: drew {name} p={probability:.3f} from {','.join(sorted(last['answers']))}",
          file=sys.stderr)
    return f"One panel answer, drawn at random ({name})", last["answers"][name]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", type=int, default=7, help="Days of history (default: 7)")
    ap.add_argument(
        "--max-bytes",
        type=int,
        default=500_000,
        help="Budget for the whole bundle; the oldest sessions are shortened first (default: 500000, 0 = none)",
    )
    ap.add_argument(
        "--deny-projects",
        default="",
        help="Comma-separated substring deny list applied to project_path",
    )
    ap.add_argument(
        "--providers",
        default="claude,codex,cursor,copilot,pi,agy",
        help="Comma-separated provider allow list",
    )
    ap.add_argument("--sesh", default=None, help="Path to sesh binary")
    ap.add_argument(
        "--panel-dir",
        type=Path,
        default=None,
        help="sesh-panel conversations directory; each panel then counts once (default: unset)",
    )
    ap.add_argument(
        "--panel-peers",
        default="claude,codex,agy",
        help="Participants whose answers are drawn with equal probability; others are a fallback",
    )
    ap.add_argument(
        "--aggregation-root",
        type=Path,
        default=None,
        help=(
            "Read sessions from a directory of mirrored home directories, one "
            "immediate subdirectory per host (each holding .claude/, .codex/, "
            ".pi/agent/, .gemini/antigravity-cli/). Passed through to sesh. Default: this machine."
        ),
    )
    ap.add_argument(
        "--archive-root",
        type=Path,
        default=None,
        help=(
            "Like --aggregation-root, but for an agent archive storing "
            "machines/<host>/<tool>/data; a symlink shim adapts it. Mutually "
            "exclusive with --aggregation-root."
        ),
    )
    ap.add_argument(
        "--shim-dir",
        type=Path,
        default=Path(".tmp/sesh-agg"),
        help=(
            "Where --archive-root builds its symlink shim "
            "(default: .tmp/sesh-agg). Unused with --aggregation-root."
        ),
    )
    ap.add_argument(
        "--sesh-cache-dir",
        type=Path,
        default=Path(".tmp/sesh-cache"),
        help=(
            "XDG_CACHE_HOME for multi-host sesh calls, so refreshing that "
            "index does not overwrite the interactive one "
            "(default: .tmp/sesh-cache)"
        ),
    )
    ap.add_argument(
        "--host",
        action="append",
        default=[],
        help=(
            "Only include sessions from this host. Repeatable; default is "
            "every host available. Ignored when reading this machine."
        ),
    )
    ap.add_argument(
        "--exclude-cwd",
        action="append",
        default=[],
        help="Drop sessions whose project_path is this directory or a descendant. Repeatable.",
    )
    args = ap.parse_args()

    sesh = find_sesh(args.sesh)
    deny = [s.strip() for s in args.deny_projects.split(",") if s.strip()]
    allow = {s.strip() for s in args.providers.split(",") if s.strip()}

    root_flags: list[str] = []
    env = os.environ.copy()
    hosts_wanted = {h.strip() for h in args.host if h.strip()}

    if args.aggregation_root is not None and args.archive_root is not None:
        print(
            "ERROR: --aggregation-root and --archive-root are mutually "
            "exclusive; --archive-root only adapts one layout into the other.",
            file=sys.stderr,
        )
        return 2

    # Both options end at the same place: an aggregation root for sesh.
    agg_root: Path | None = None
    hosts_found: list[str] = []
    if args.aggregation_root is not None:
        agg_root = args.aggregation_root.expanduser().resolve()
        if not agg_root.is_dir():
            print(f"ERROR: aggregation root not found: {agg_root}", file=sys.stderr)
            return 1
        hosts_found = sorted(d.name for d in agg_root.iterdir() if d.is_dir())
        if not hosts_found:
            print(f"ERROR: aggregation root {agg_root} holds no hosts.", file=sys.stderr)
            return 1
    elif args.archive_root is not None:
        agg_root, hosts_found = build_shim(
            args.archive_root.expanduser().resolve(),
            args.shim_dir.expanduser().resolve(),
        )

    if agg_root is not None:
        root_flags = ["--aggregation-root", str(agg_root)]
        # Must be absolute: the XDG base-directory spec requires a relative
        # XDG_CACHE_HOME to be IGNORED, so a relative value here silently
        # falls back to ~/.cache and shares state with interactive use.
        cache = args.sesh_cache_dir.expanduser().resolve()
        cache.mkdir(parents=True, exist_ok=True)
        env["XDG_CACHE_HOME"] = str(cache)
        # Private text that this script kept here until 2026-12-27.
        (cache / "pulse-excerpts.json").unlink(missing_ok=True)
        unknown = hosts_wanted - set(hosts_found)
        if unknown:
            print(
                f"WARN: --host names no available host: {', '.join(sorted(unknown))}; "
                f"available: {', '.join(hosts_found)}",
                file=sys.stderr,
            )
        print(
            f"# multi-host: {host_summary(agg_root, hosts_found, hosts_wanted)}",
            file=sys.stderr,
        )
    elif hosts_wanted:
        print(
            "WARN: --host has no effect without --aggregation-root or --archive-root",
            file=sys.stderr,
        )

    excludes: list[Path] = []
    for raw in args.exclude_cwd:
        try:
            excludes.append(Path(raw).expanduser().resolve(strict=False))
        except (OSError, RuntimeError) as exc:
            print(f"WARN: could not resolve --exclude-cwd {raw!r}: {exc}", file=sys.stderr)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=args.since)
    # Twice the window: a scheduled prompt can be written days ahead.
    origin_cutoff = now - timedelta(days=2 * args.since)

    recent: list[dict] = []
    temporary = unplaced = 0

    def in_scope(s: dict) -> bool:
        """Whether a session belongs in the bundle."""
        nonlocal temporary, unplaced
        if not since(s, cutoff):
            return False
        if s.get("provider") not in allow:
            return False
        if hosts_wanted and s.get("host") not in hosts_wanted:
            return False
        path = s.get("project_path", "") or ""
        if s["provider"] == "agy" and path.endswith("/.gemini/antigravity-cli/brain"):
            # Its folder comes only from the index, and without one the rules
            # for temporary folders and panels cannot see an automated run.
            unplaced += 1
            return False
        if any(d in path for d in deny):
            return False
        if excerpt.is_temporary(path):
            temporary += 1
            return False
        if excludes and path:
            try:
                rp = Path(path).expanduser().resolve(strict=False)
                if any(rp == e or rp.is_relative_to(e) for e in excludes):
                    return False
            except (OSError, RuntimeError):
                if any(path == str(e) or path.startswith(str(e) + os.sep) for e in excludes):
                    return False
        return True

    def since(s: dict, limit: datetime) -> bool:
        when = excerpt.local_time(s.get("timestamp"))
        return when is not None and when >= limit

    sesh_cmd = [sesh, *root_flags]
    warned: set[str] = set()
    sessions, calls, failure = [], [], None
    start = perf_counter()
    listed = 0.0
    try:
        if agg_root is None:  # the index is only read back in local mode
            refreshed = subprocess.run([*sesh_cmd, "refresh"], capture_output=True, text=True, env=env)
            warn_all(refreshed.stderr, warned)
        sessions = list_sessions(sesh_cmd, env, warned)
        listed = perf_counter() - start
        # Any host and provider: an agent working elsewhere can send a prompt.
        for s in export(sesh_cmd, [r for r in sessions if since(r, origin_cutoff)], env, warned):
            if "error" in s:
                known = f"{s['provider']} {s['id']}: {s['error']}"
                if "timestamp" not in s or in_scope(s):
                    print(f"WARN: sesh export failed: {known}", file=sys.stderr)
                    if "timestamp" in s:
                        recent.append({**s, "body": {"size": 0, "turns": [], "answer": "(export failed)",
                                                     "answer_id": ""}})
                else:
                    print(f"# turn origin: could not read {known}", file=sys.stderr)
                continue
            if "subagents_error" in s:
                print(f"# turn origin: no subagents for {s['provider']} {s['id']}: "
                      f"{s['subagents_error']}", file=sys.stderr)
            # A session with several copies can have some outside a window.
            if since(s, origin_cutoff):
                calls.extend(tool_calls(s))
            if in_scope(s):
                body = excerpt.condense((m["role"], m["content"], m["timestamp"])
                                        for m in s["messages"] if m["content_type"] == "text")
                recent.append({**{k: v for k, v in s.items() if k not in ("messages", "subagents")},
                               "body": body})
    except (SeshFailed, OSError, ValueError) as exc:
        failure = exc
        sessions, calls, recent, temporary, unplaced = [], [], [], 0, 0
        print(f"WARN: session history is unavailable, sesh 0.29.0 or later is needed: {exc}",
              file=sys.stderr)
    exported = perf_counter() - start - listed

    if unplaced:
        print(f"WARN: skipped {unplaced} Antigravity sessions whose folder is not in the index",
              file=sys.stderr)
    panels = excerpt.load_panels(args.panel_dir.expanduser() if args.panel_dir else None)
    peers = [p.strip() for p in args.panel_peers.split(",") if p.strip()]
    recent, leads, standalone, copies = place_panels(recent, sessions, panels, peers, cutoff)

    entries = []
    total_in = 0
    day_ago = now - timedelta(days=1)

    def add(project, when, origin, name, summary, turns, answers):
        flag = " | active in last 24h" if when >= day_ago else ""
        summary = (summary or "").strip().replace("\n", " ")[:160]
        header = f"### {origin} | {when.astimezone().isoformat(timespec='minutes')} | {name}{flag}"
        entries.append({"project": project, "id": name, "sent": set(), "when": when, "recent": when >= day_ago, "turns": turns,
                        "header": f"{header}\n_Summary:_ {summary}\n", "answers": answers})

    for s in recent:
        sid, provider, model = s["id"], s.get("provider", "?"), s.get("model", "?")
        when = datetime.fromisoformat(s["timestamp"].replace("Z", "+00:00"))
        origin = f"{s['host']} | " if s.get("host") else ""
        body = s["body"]
        total_in += body["size"]
        answers = [("Final answer", body["answer"])]
        panel = leads.get(sid)
        if panel:
            sampled = panel_answer(panel, peers)
            # Keep the lead's own answer only when the talk went on past the panel.
            same = {excerpt.fingerprint(t) for r in panel["rounds"] for t in r["answers"].values()}
            answers = [sampled] + ([] if body["answer_id"] in same else answers) if sampled else answers
        add(s.get("project_path") or "(unknown)", when, f"{origin}{provider} | {model}", sid,
            s.get("summary"), body["turns"], answers)
    for panel in standalone:
        last = panel["rounds"][-1]
        turns = [[excerpt.local_day(datetime.fromtimestamp(r["time"], timezone.utc)),
                  excerpt.cut(r["question"], excerpt.STORED_TURN)] for r in panel["rounds"]]
        sampled = panel_answer(panel, peers)
        total_in += sum(len(r["question"]) for r in panel["rounds"])
        add("(sesh-panel)", datetime.fromtimestamp(last["time"], timezone.utc), "panel", panel["id"],
            panel["rounds"][0]["question"], turns, [sampled] if sampled else [])

    start = perf_counter()
    mark_agent_turns(entries, calls)
    matched = perf_counter() - start

    levels = excerpt.fit(entries, args.max_bytes)
    scope = ""
    if agg_root is not None:
        which = ", ".join(sorted(hosts_wanted)) if hosts_wanted else "all available hosts"
        scope = f", from {which}"
    out = [f"# sesh sessions (last {args.since} days, {len(entries)} sessions{scope})\n"]
    omitted = levels.count(excerpt.OMIT)
    if omitted:
        out.append(f"({omitted} of the oldest sessions omitted to fit the size budget)\n")
    if failure:
        out.append("(session history could not be read, so recent work is missing here)\n")
    elif not entries:
        out.append("(no sessions in window)\n")
    by_project: dict[str, list] = defaultdict(list)
    for entry, level in zip(entries, levels):
        if level < excerpt.OMIT:
            by_project[entry["project"]].append((entry, level))
    for project in sorted(by_project):
        out.append(f"\n## {project}\n")
        for entry, level in sorted(by_project[project], key=lambda x: x[0]["when"], reverse=True):
            out.append(excerpt.render(entry, level))
    text = "\n".join(out)
    print(text)
    print(f"# skipped: temporary={temporary} panel_copies={copies}", file=sys.stderr)
    print(f"# detail: full={levels.count(0)} short={levels.count(1)} brief={levels.count(2)} "
          f"omitted={omitted} bytes={len(text.encode())} budget={args.max_bytes}", file=sys.stderr)

    print(f"# sesh list={listed:.3f}s export={exported:.3f}s origin={matched:.3f}s", file=sys.stderr)
    print(
        f"\n# Bundle stats: {total_in} chars in, {len(text)} chars out",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
