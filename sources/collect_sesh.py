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

Aggregation uses an isolated XDG_CACHE_HOME. With a recognized sesh
0.29.0 virtualenv, one discovery supplies all exports and Pulse caches
excerpts there. Other installations use CLI export, which cannot safely
disambiguate duplicate IDs within a provider, so those sessions are
skipped with a warning.

Sessions run in temporary folders are tests and are skipped. With
--panel-dir, a sesh-panel question counts once: the reader's turns come
from the conversation it was asked in, and one participant's answer is
drawn at random.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter


sys.path.insert(0, str(Path(__file__).resolve().parent))  # the batch worker runs with -I

import session_excerpt as excerpt  # noqa: E402
import turn_origin  # noqa: E402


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


# Keep private API access pinned. Reuse discovery's Codex providers because
# constructing one per export would rescan every rollout for child threads.
BATCH_VERSION = "0.29.0"
UNSUPPORTED = 78


def batch_python(binary: str) -> Path | None:
    """Recognize a Python console script installed in its own virtualenv."""
    path = Path(binary).resolve()
    if not (path.parent.parent / "pyvenv.cfg").is_file():
        return None
    try:
        with path.open("rb") as f:
            first = f.readline(4096).rstrip()
            if b"from sesh.cli import main" not in f.read(4096):
                return None
    except OSError:
        return None
    for name in ("python3", "python"):
        interpreter = path.with_name(name)
        if first == b"#!" + os.fsencode(interpreter) and os.access(interpreter, os.X_OK):
            return interpreter
    return None


def discover(root: Path):
    from sesh.cache import SessionCache, _session_to_dict
    from sesh.discovery import _aggregated_providers, _run_discovery
    from sesh.providers.codex import CodexProvider

    cache = SessionCache()
    providers = []
    for host in sorted(root.iterdir()):
        if host.is_dir() and not host.name.startswith("."):
            providers.extend(_aggregated_providers(host, host.name, cache))
    _, groups = _run_discovery(providers, cache)
    cache.save()
    codex = {p.host: p for p in providers if isinstance(p, CodexProvider)}
    return [_session_to_dict(s) for group in groups.values() for s in group], codex


def cache_key(row, session):
    """Cache only layouts where we can enumerate all message inputs."""
    if not session.source_path:
        return None
    files = [Path(session.source_path)]
    if row["provider"] == "claude":
        from sesh.providers.claude import _session_files
        if not files[0].is_dir():
            return None
        files = _session_files(files[0], session.id)
    elif row["provider"] not in ("codex", "pi", "agy"):
        return None

    revisions = []
    for path in files:
        stat = path.stat()
        revisions.append((str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size,
                          stat.st_mtime_ns, stat.st_ctime_ns))
    key = [BATCH_VERSION, "turns-v2", row, revisions]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def batch_condense(row, root, codex, previous, current, times):
    from sesh.cache import _dict_to_session
    from sesh.cli import _provider_for_session
    from sesh.models import filter_messages

    session = _dict_to_session(row)
    provider = (codex[session.host] if row["provider"] == "codex"
                else _provider_for_session(session, root))
    key = cache_key(row, session)
    if key in previous:
        current[key] = previous[key]
        return previous[key]

    start = perf_counter()
    messages = filter_messages(provider.get_messages(session))
    result = excerpt.condense((m.role, m.content, m.timestamp) for m in messages)
    times["load"] += perf_counter() - start
    if key and messages and key == cache_key(row, session):
        current[key] = result
    return result


def tool_calls(rows, root, codex, since):
    """Yield (session, time, tool, input) for every tool call since a time, any host."""
    from sesh.cache import _dict_to_session
    from sesh.cli import _provider_for_session

    for row in rows:
        ended = excerpt.local_time(row.get("timestamp"))
        if not ended or ended < since:
            continue
        try:
            session = _dict_to_session(row)
            provider = (codex[session.host] if row["provider"] == "codex"
                        else _provider_for_session(session, root))
            bodies = [provider.get_messages(session)]
        except Exception as exc:
            print(f"# turn origin: could not read {row['provider']} {row['id']}: {exc}", file=sys.stderr)
            continue
        try:
            if hasattr(provider, "load_subagents"):
                bodies += [body for _, body in provider.load_subagents(session)]
        except Exception as exc:
            print(f"# turn origin: no subagents for {row['provider']} {row['id']}: {exc}", file=sys.stderr)
        for body in bodies:
            for message in body:
                if message.content_type == "tool_use" and message.tool_input:
                    yield (row["id"], excerpt.local_time(message.timestamp),
                           message.tool_name, message.tool_input)


def mark_agent_turns(entries, sessions, root, codex, days):
    """Record in each entry which turns another agent sent."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    turns = [((n, i), entry["id"], excerpt.local_time(turn[2]), turn[1])
             for n, entry in enumerate(entries) for i, turn in enumerate(entry["turns"]) if len(turn) > 2]
    found = turn_origin.agent_sent(turns, tool_calls(sessions, root, codex, since))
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


def read_excerpts(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)
                    and v.keys() == {"size", "turns", "answer", "answer_id"}}
    except (OSError, ValueError):
        pass
    return {}


def save_excerpts(path, data):
    # Retain only excerpts from the current window.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(data, f)
        tmp.replace(path)
    except OSError as exc:
        print(f"WARN: could not save sesh excerpts: {exc}", file=sys.stderr)
        if tmp is not None:
            tmp.unlink(missing_ok=True)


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
    ap.add_argument("--cli-only", action="store_true", help="Disable batch export and excerpt caching")
    ap.add_argument("--batch-worker", action="store_true", help=argparse.SUPPRESS)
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

    if args.batch_worker:
        os.environ["XDG_CACHE_HOME"] = str(args.sesh_cache_dir.expanduser().resolve())
        try:
            import sesh as package
        except ImportError:
            return UNSUPPORTED
        if not (args.archive_root or args.aggregation_root):
            return UNSUPPORTED
        version = getattr(package, "__version__", None)
        if version != BATCH_VERSION:
            # pulse.sh records a WARN as a gap, so an upgrade cannot quietly
            # leave every later run on the reduced path.
            print(f"WARN: sesh is {version}, but batch export supports only {BATCH_VERSION}; "
                  "using the slower CLI export, which does not label prompts sent by agents",
                  file=sys.stderr)
            return UNSUPPORTED
    elif (args.archive_root or args.aggregation_root) and not args.cli_only:
        interpreter = batch_python(sesh)
        if interpreter:
            status = subprocess.call([str(interpreter), "-I", str(Path(__file__).resolve()),
                                      "--batch-worker", *sys.argv[1:]])
            if status != UNSUPPORTED:
                return status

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

    def sesh_cmd(*rest: str) -> list[str]:
        return [sesh, *root_flags, *rest]

    excludes: list[Path] = []
    for raw in args.exclude_cwd:
        try:
            excludes.append(Path(raw).expanduser().resolve(strict=False))
        except (OSError, RuntimeError) as exc:
            print(f"WARN: could not resolve --exclude-cwd {raw!r}: {exc}", file=sys.stderr)

    times = dict.fromkeys(("discovery", "load", "origin", "cli_export"), 0.0)
    start = perf_counter()
    previous, current = {}, {}
    if args.batch_worker:
        sessions, codex = discover(agg_root)
        excerpt_file = cache / "pulse-excerpts.json"
        previous = read_excerpts(excerpt_file)
        print(f"# sesh {BATCH_VERSION} batch", file=sys.stderr)
    else:
        print("# sesh CLI (no excerpt cache)", file=sys.stderr)
        try:
            subprocess.check_call(sesh_cmd("refresh"), stdout=subprocess.DEVNULL, env=env)
            sessions = json.loads(subprocess.check_output(sesh_cmd("sessions"), text=True, env=env))
        except (subprocess.CalledProcessError, ValueError) as exc:
            print(f"ERROR: sesh discovery failed: {exc}", file=sys.stderr)
            return 1
    times["discovery"] = perf_counter() - start
    identities = Counter((s["provider"], s["id"]) for s in sessions)
    seen = set()
    duplicates = 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.since)

    recent: list[dict] = []
    temporary = unplaced = 0
    for s in sessions:
        ts = s.get("timestamp")
        if not ts:
            continue
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if t < cutoff:
            continue
        if s.get("provider") not in allow:
            continue
        if hosts_wanted and s.get("host") not in hosts_wanted:
            continue
        path = s.get("project_path", "") or ""
        if s["provider"] == "agy" and path.endswith("/.gemini/antigravity-cli/brain"):
            # Its folder comes only from the index, and without one the rules
            # for temporary folders and panels cannot see an automated run.
            unplaced += 1
            continue
        if any(d in path for d in deny):
            continue
        if excerpt.is_temporary(path):
            temporary += 1
            continue
        if excludes and path:
            try:
                rp = Path(path).expanduser().resolve(strict=False)
                if any(rp == e or rp.is_relative_to(e) for e in excludes):
                    continue
            except (OSError, RuntimeError):
                if any(path == str(e) or path.startswith(str(e) + os.sep) for e in excludes):
                    continue
        if args.batch_worker and s.get("source_path"):
            identity = (s.get("host"), s["provider"], s["id"], Path(s["source_path"]).resolve())
            if identity in seen:
                duplicates += 1
                continue
            seen.add(identity)
        elif not args.batch_worker and (
            s["id"] == "last" or s["id"].startswith("-") or identities[s["provider"], s["id"]] > 1
        ):
            # CLI export takes only provider + ID, even with a host filter, so
            # it could return the wrong session. Skip this one: a single
            # repeated ID must not cost the whole brief. pulse.sh records the
            # warning as a collection gap.
            print("WARN: skipped a session whose ID the sesh CLI cannot resolve to one source",
                  file=sys.stderr)
            continue
        recent.append(s)

    if unplaced:
        print(f"WARN: skipped {unplaced} Antigravity sessions whose folder is not in the index",
              file=sys.stderr)
    panels = excerpt.load_panels(args.panel_dir.expanduser() if args.panel_dir else None)
    peers = [p.strip() for p in args.panel_peers.split(",") if p.strip()]
    recent, leads, standalone, copies = place_panels(recent, sessions, panels, peers, cutoff)

    entries = []
    total_in = 0
    day_ago = datetime.now(timezone.utc) - timedelta(days=1)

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
        try:
            if args.batch_worker:
                body = batch_condense(s, agg_root, codex, previous, current, times)
            else:
                start = perf_counter()
                doc = json.loads(subprocess.check_output(
                    sesh_cmd("export", sid, "--provider", provider, "--format", "json", "--no-agents"),
                    text=True, env=env))
                times["cli_export"] += perf_counter() - start
                body = excerpt.condense((m["role"], m.get("content"), m.get("timestamp"))
                                        for m in doc["messages"])
        except Exception as exc:
            print(f"WARN: sesh export failed: {exc}", file=sys.stderr)
            body = {"size": 0, "turns": [], "answer": "(export failed)", "answer_id": ""}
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

    if args.batch_worker:
        start = perf_counter()
        # Twice the window: a scheduled prompt can be written days ahead.
        mark_agent_turns(entries, sessions, agg_root, codex, 2 * args.since)
        times["origin"] = perf_counter() - start
    else:
        print("# turn origin: not checked in CLI mode", file=sys.stderr)

    levels = excerpt.fit(entries, args.max_bytes)
    scope = ""
    if agg_root is not None:
        which = ", ".join(sorted(hosts_wanted)) if hosts_wanted else "all available hosts"
        scope = f", from {which}"
    out = [f"# sesh sessions (last {args.since} days, {len(entries)} sessions{scope})\n"]
    omitted = levels.count(excerpt.OMIT)
    if omitted:
        out.append(f"({omitted} of the oldest sessions omitted to fit the size budget)\n")
    if not entries:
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

    if args.batch_worker:
        save_excerpts(excerpt_file, current)
    hits = len(current.keys() & previous.keys())
    stages = " ".join(f"{name}={duration:.3f}s" for name, duration in times.items())
    print(f"# sesh {stages} cache_hits={hits} duplicate_sources={duplicates}", file=sys.stderr)
    print(
        f"\n# Bundle stats: {total_in} chars in, {len(text)} chars out",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
