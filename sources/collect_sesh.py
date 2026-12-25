#!/usr/bin/env python3
"""Collect recent sesh sessions for the distill stage.

Uses sesh discovery to find sessions within the last --since N
days, groups them by project path, and emits the markdown export of
each (truncated head + tail). Provides a view of recent coding work
to feed the distill prompt. Requires `sesh` on $PATH; see
https://github.com/ddarmon/sesh.

By default this reads the sessions on THIS machine, so a brief built on
an always-on host reflects only that host's work. Two options widen it:

--aggregation-root is the general one and is handed straight to sesh,
which reads a directory of mirrored home directories -- one immediate
subdirectory per host, each holding .claude/, .codex/, .pi/agent/.
Anything producing that shape works: rsync, Syncthing, a mounted
backup, an NFS export.

--archive-root is a convenience adapter for one layout that does not,
an agent archive storing machines/<host>/<tool>/data/. build_shim()
symlinks that into the shape above and is rebuilt every run, so hosts
joining or leaving the archive need no config change.

Either way sesh reports a host per session, exposed on each ### line
and selectable with --host.

Aggregation uses an isolated XDG_CACHE_HOME. With a recognized sesh
0.27.0 virtualenv, one discovery supplies all exports and Pulse caches
excerpts there. Other installations use CLI export, which cannot safely
disambiguate duplicate IDs within a provider, so those sessions are
skipped with a warning.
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


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return f"{text[:half]}\n\n[... truncated {len(text) - max_chars} chars ...]\n\n{text[-half:]}"


# Archive layout -> the mirrored-$HOME layout sesh's aggregation mode wants.
SHIM_LAYOUT = {
    "claude/data": ".claude",
    "codex/data": ".codex",
    "pi/data": ".pi/agent",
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
BATCH_VERSION = "0.27.0"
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


def cache_key(row, session, provider, budget):
    """Cache only layouts where we can enumerate all Markdown inputs."""
    if not session.source_path:
        return None
    files = [Path(session.source_path)]
    if row["provider"] == "codex":
        files.extend(Path(c["file_path"]) for c in provider._subagents_by_root.get(session.id, []))
    elif row["provider"] == "claude":
        from sesh.providers.claude import _session_files
        # Agent sidecars and workflow layouts can vary. Render those afresh.
        if not files[0].is_dir() or any(provider._subagent_files(session)):
            return None
        files = _session_files(files[0], session.id)
    elif row["provider"] != "pi":
        return None

    revisions = []
    for path in files:
        stat = path.stat()
        revisions.append((str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size,
                          stat.st_mtime_ns, stat.st_ctime_ns))
    key = [BATCH_VERSION, "md-default-agents-v1", budget, row, revisions]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def batch_excerpt(row, root, codex, budget, previous, current, times):
    from sesh.cache import _dict_to_session
    from sesh.cli import _provider_for_session
    from sesh.export import format_session_markdown
    from sesh.models import filter_messages

    session = _dict_to_session(row)
    provider = (codex[session.host] if row["provider"] == "codex"
                else _provider_for_session(session, root))
    key = cache_key(row, session, provider, budget)
    if key in previous:
        current[key] = previous[key]
        return previous[key]

    start = perf_counter()
    messages = filter_messages(provider.get_messages(session))
    agents = []
    if hasattr(provider, "load_subagents"):
        agents = [(meta, filter_messages(body)) for meta, body in provider.load_subagents(session)]
    times["load"] += perf_counter() - start
    start = perf_counter()
    md = format_session_markdown(session, messages, agents) + "\n"
    md = md.replace("\r\n", "\n").replace("\r", "\n")  # match subprocess text mode
    times["render"] += perf_counter() - start
    start = perf_counter()
    result = len(md), truncate(md, budget)
    times["truncate"] += perf_counter() - start
    if key and messages and key == cache_key(row, session, provider, budget):
        current[key] = result
    return result


def read_excerpts(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, list) and len(v) == 2
                    and isinstance(v[0], int) and isinstance(v[1], str)}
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", type=int, default=7, help="Days of history (default: 7)")
    ap.add_argument(
        "--max-chars",
        type=int,
        default=4000,
        help="Per-session truncation budget (default: 4000)",
    )
    ap.add_argument(
        "--deny-projects",
        default="",
        help="Comma-separated substring deny list applied to project_path",
    )
    ap.add_argument(
        "--providers",
        default="claude,codex,cursor,copilot,pi",
        help="Comma-separated provider allow list",
    )
    ap.add_argument("--sesh", default=None, help="Path to sesh binary")
    ap.add_argument(
        "--aggregation-root",
        type=Path,
        default=None,
        help=(
            "Read sessions from a directory of mirrored home directories, one "
            "immediate subdirectory per host (each holding .claude/, .codex/, "
            ".pi/agent/). Passed through to sesh. Default: this machine."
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
        if not (args.archive_root or args.aggregation_root) or getattr(package, "__version__", None) != BATCH_VERSION:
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

    times = dict.fromkeys(("discovery", "load", "render", "truncate", "cli_export"), 0.0)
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
        if any(d in path for d in deny):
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

    scope = ""
    if agg_root is not None:
        which = ", ".join(sorted(hosts_wanted)) if hosts_wanted else "all available hosts"
        scope = f", from {which}"
    print(f"# sesh sessions (last {args.since} days, {len(recent)} sessions{scope})")
    print()

    if not recent:
        print("(no sessions in window)")

    by_project: dict[str, list[dict]] = defaultdict(list)
    for s in recent:
        by_project[s.get("project_path", "(unknown)")].append(s)

    total_in = total_out = 0
    for project in sorted(by_project):
        print(f"\n## {project}\n")
        for s in sorted(by_project[project], key=lambda x: x.get("timestamp", ""), reverse=True):
            sid = s["id"]
            ts = s.get("timestamp", "?")
            summary = (s.get("summary") or "").strip().replace("\n", " ")[:160]
            provider = s.get("provider", "?")
            model = s.get("model", "?")
            origin = f"{s['host']} | " if s.get("host") else ""
            print(f"### {origin}{provider} | {model} | {ts} | {sid}")
            print(f"_Summary:_ {summary}")
            print()
            try:
                if args.batch_worker:
                    length, truncated = batch_excerpt(
                        s, agg_root, codex, args.max_chars, previous, current, times)
                else:
                    start = perf_counter()
                    md = subprocess.check_output(
                        sesh_cmd("export", sid, "--provider", provider, "--format", "md"),
                        text=True, env=env)
                    times["cli_export"] += perf_counter() - start
                    start = perf_counter()
                    length, truncated = len(md), truncate(md, args.max_chars)
                    times["truncate"] += perf_counter() - start
            except Exception as exc:
                print(f"WARN: sesh export failed: {exc}", file=sys.stderr)
                print("_(export failed)_\n")
                continue
            total_in += length
            total_out += len(truncated)
            print(truncated)
            print()

    if args.batch_worker:
        save_excerpts(excerpt_file, current)
    hits = len(current.keys() & previous.keys())
    stages = " ".join(f"{name}={duration:.3f}s" for name, duration in times.items())
    print(f"# sesh {stages} cache_hits={hits} duplicate_sources={duplicates}", file=sys.stderr)
    print(
        f"\n# Bundle stats: {total_in} chars in, {total_out} chars out",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
