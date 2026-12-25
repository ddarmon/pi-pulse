#!/usr/bin/env python3
"""Deterministically filter scout's signal sheet against the URL ledgers.

Reads the raw signal sheet (scout's stdout, `.tmp/signals_raw.md`),
drops signals already surfaced in `memory/seen_urls.jsonl` or still
within a cooldown from `memory/unfetchable_urls.jsonl`, dedupes repeated URLs within the sheet, and
writes the surviving sheet to stdout in the same shape.

This moves the "not already seen" gate out of the scout prompt and
into code: the scout model still receives the ledger as context so it
doesn't waste query budget on seen URLs, but set membership over
normalized URLs is enforced here, where it is exact. URL
normalization is shared with append_seen.py so both sides of the
ledger agree.

Only repeated broker-confirmed denials on distinct URLs across runs
can block a host. All failure cooldowns expire. --recent-unavailable
shows the active exclusions to scout, with a cap on individual URLs.

A signal whose URL is a review or reader page wrapping one arXiv paper
(`pith.science/paper/<id>`, `alphaxiv.org/abs/<id>`) is rewritten to
`https://arxiv.org/abs/<id>` before any ledger check. The wrapper is
not the primary source, and it is the less reliable fetch: pith.science
answered one expand fetch with a 202 stub and no text, the card's
fallback search found only the same stub, and the slot dropped. The
rewrite also lets the seen ledger recognize a paper already surfaced
under its arXiv URL. Each rewrite is reported on stderr as
`REWROTE signal=<id> from=<url> to=<url>`.

Each dropped signal is reported on stderr as
`FILTERED signal=<id> reason=<reason> url=<url>`. If no signal
survives, stdout is empty -- pulse.sh treats an empty signal sheet as
a fatal stage failure, which is the correct loud outcome.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urlsplit

from append_seen import normalize
from privacy import find_private_markers
from scrub_memo import redact_terms
from source_failures import COOLDOWN_DAYS, classify
from url_policy import UrlPolicyError, validate_public_url

SIGNAL_RE = re.compile(r"^## Signal\s+(\S+)\s*$")
URL_RE = re.compile(r"^\s*-\s*url:\s*(\S+)\s*$")
SHEET_H1_RE = re.compile(r"^# Signals\b")
DEFAULT_HOST_BLOCK_THRESHOLD = 2
# Resolvers front every publisher, so blocking one would ban an entire
# class of academic signals over failures that belong to the targets it
# redirects to. Their exact URLs are still blocked per-URL as usual.
NEVER_BLOCK_HOSTS = frozenset({"doi.org", "dx.doi.org", "hdl.handle.net"})
# Host -> path prefix of pages that wrap a single arXiv paper. Only hosts
# observed in the pipeline's own ledgers; extend from evidence.
ARXIV_WRAPPERS = {
    "pith.science": "/paper/",
    "alphaxiv.org": "/abs/",
}
ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}(?:v\d+)?)/?$")


def load_ledger(path: Path) -> set[str]:
    """Return the set of normalized URLs in a JSONL ledger.

    A missing ledger is an empty set, not an error: the unfetchable
    ledger does not exist until the first recorded drop.
    """
    urls: set[str] = set()
    if not path.is_file():
        return urls
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        url = entry.get("url") if isinstance(entry, dict) else None
        if isinstance(url, str) and url:
            try:
                validate_public_url(url)
            except UrlPolicyError:
                continue
            urls.add(normalize(url))
    return urls


def host_key(value: str) -> str:
    """The blocking key for a host or URL: lowercase, no `www.` prefix.

    A publisher that refuses `www.mdpi.com` refuses `mdpi.com`, so the
    two must not count as separate sources.
    """
    host = value.strip().lower()
    if "//" in host or "/" in host:
        host = urlsplit(host if "//" in host else f"//{host}").hostname or ""
    host = host.rstrip(".")
    return host[4:] if host.startswith("www.") else host


def active_failures(path: Path, threshold: int, today: date) -> tuple[dict[str, date], set[str]]:
    """Read old and new rows. Count redirect aliases to one destination once."""
    urls: dict[str, date] = {}
    denied: dict[str, set[str]] = defaultdict(set)
    runs: dict[str, set[str]] = defaultdict(set)
    if not path.is_file():
        return urls, set()
    for line in path.read_text(errors="replace").splitlines():
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            observed = date.fromisoformat(entry["date"])
            category = entry.get("category") or classify(str(entry.get("reason")), legacy=True)
            if not 0 <= (today - observed).days < COOLDOWN_DAYS[category]:
                continue
            url = entry["url"]
            if not isinstance(url, str) or find_private_markers(url) or find_private_markers(unquote(url)):
                continue
            validate_public_url(url)
            url = normalize(url)
            urls[url] = max(observed, urls.get(url, observed))
            if category != "access-denied" or threshold <= 0:
                continue
            target = entry.get("failed_url") or url
            if not isinstance(target, str):
                continue
            validate_public_url(target)
            host = host_key(str(entry.get("host") or urlsplit(target).hostname or ""))
            if not host or host in NEVER_BLOCK_HOSTS or find_private_markers(host):
                continue
            if not re.fullmatch(r"[a-z0-9.-]+", host):
                continue
            validate_public_url(f"https://{host}")
            denied[host].add(normalize(target.partition("?")[0]))
            runs[host].add(str(entry.get("run_id") or observed))
        except (KeyError, TypeError, ValueError):
            continue
    return urls, {
        host for host, targets in denied.items()
        if len(targets) >= max(2, threshold) and len(runs[host]) >= 2
    }


def split_sheet(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split the sheet into (header_lines, [(signal_id, block_lines), ...])."""
    header: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    current_id: str | None = None
    current: list[str] = []

    for line in text.splitlines():
        m = SIGNAL_RE.match(line)
        if m:
            if current_id is not None:
                blocks.append((current_id, current))
            current_id = m.group(1)
            current = [line]
        elif current_id is None:
            header.append(line)
        else:
            current.append(line)

    if current_id is not None:
        blocks.append((current_id, current))

    return header, blocks


def block_url(lines: list[str]) -> str | None:
    fields = [line for line in lines if re.match(r"^\s*-\s*url:", line)]
    match = URL_RE.match(fields[0]) if len(fields) == 1 else None
    return match.group(1) if match else None


def arxiv_unwrap(url: str) -> str | None:
    """The arXiv abstract URL behind a known wrapper page, else None."""
    parts = urlsplit(url)
    prefix = ARXIV_WRAPPERS.get(host_key(parts.hostname or ""))
    if prefix is None or not parts.path.startswith(prefix):
        return None
    m = ARXIV_ID_RE.fullmatch(parts.path[len(prefix):])
    return f"https://arxiv.org/abs/{m.group(1)}" if m else None


def replace_url(lines: list[str], url: str) -> list[str]:
    """Rewrite the block's first `- url:` line, keeping its indentation."""
    out = list(lines)
    for index, line in enumerate(out):
        if URL_RE.match(line):
            out[index] = line[: line.index("url:")] + f"url: {url}"
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("signals", nargs="?", type=Path, help="Raw signal sheet (.tmp/signals_raw.md)")
    ap.add_argument(
        "--seen",
        type=Path,
        default=Path("memory/seen_urls.jsonl"),
        help="Seen-URL ledger (default: memory/seen_urls.jsonl)",
    )
    ap.add_argument(
        "--unfetchable",
        type=Path,
        default=Path("memory/unfetchable_urls.jsonl"),
        help="Unfetchable-URL ledger (default: memory/unfetchable_urls.jsonl)",
    )
    ap.add_argument(
        "--host-block-threshold",
        type=int,
        default=DEFAULT_HOST_BLOCK_THRESHOLD,
        help="Block after distinct denied URLs in at least two runs (minimum 2) "
        f"(default: {DEFAULT_HOST_BLOCK_THRESHOLD}; 0 disables host blocking)",
    )
    ap.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    ap.add_argument("--recent-unavailable", action="store_true")
    args = ap.parse_args()
    unfetchable, blocked_hosts = active_failures(
        args.unfetchable, args.host_block_threshold, args.as_of
    )
    if args.recent_unavailable:
        print("# Temporarily unavailable sources")
        for host in sorted(blocked_hosts):
            print(f"- Host: {host}")
        for url in sorted(unfetchable, key=unfetchable.get, reverse=True)[:40]:
            print(f"- URL: {url}")
        return 0
    if args.signals is None:
        ap.error("signals is required unless --recent-unavailable is given")

    seen = load_ledger(args.seen)

    text = args.signals.read_text(errors="replace")
    header, blocks = split_sheet(text)

    kept: list[list[str]] = []
    in_sheet: set[str] = set()
    drops = 0
    counts = Counter(key for key, _ in blocks)
    for signal_id, lines in blocks:
        if counts[signal_id] > 1 or not re.fullmatch(r"S[0-9]+", signal_id):
            drops += 1
            print("FILTERED reason=invalid-or-duplicate-signal-id", file=sys.stderr)
            continue
        raw_url = block_url(lines)
        reason = None
        if raw_url is None:
            reason = "missing-url"
            url = ""
        else:
            decoded = unquote_plus(raw_url)
            private_markers = set(find_private_markers(raw_url)) | set(find_private_markers(decoded))
            if redact_terms(raw_url + "\n" + decoded, Path("memory/private_terms.txt"))[1]:
                private_markers.add("private-term")
            if private_markers:
                url = ""
                reason = f"private-url:{','.join(sorted(private_markers))}"
            else:
                try:
                    validate_public_url(raw_url)
                except UrlPolicyError as exc:
                    url = ""
                    reason = f"invalid-url:{exc}"
                else:
                    unwrapped = arxiv_unwrap(raw_url)
                    if unwrapped:
                        print(
                            f"REWROTE signal={signal_id} from={raw_url} to={unwrapped}",
                            file=sys.stderr,
                        )
                        lines = replace_url(lines, unwrapped)
                        raw_url = unwrapped
                    url = normalize(raw_url)
                    if url in seen:
                        reason = "seen-url"
                    elif url in unfetchable:
                        reason = "unfetchable-url"
                    elif host_key(url) in blocked_hosts:
                        reason = "unfetchable-host"
                    elif url in in_sheet:
                        reason = "duplicate-in-sheet"
        if reason:
            drops += 1
            logged_url = raw_url or "(none)"
            if reason.startswith(("private-url:", "invalid-url:")):
                logged_url = "(redacted-invalid-url)"
            print(
                f"FILTERED signal={signal_id} reason={reason} url={logged_url}",
                file=sys.stderr,
            )
            continue
        in_sheet.add(url)
        kept.append(lines)

    print(
        f"# filter_signals: kept {len(kept)} of {len(blocks)} signals "
        f"(seen ledger: {len(seen)} urls, unfetchable ledger: {len(unfetchable)} urls, "
        f"blocked hosts: {len(blocked_hosts)})",
        file=sys.stderr,
    )

    if not kept:
        # Empty stdout on purpose: pulse.sh's empty-output guard turns
        # this into a loud stage failure rather than a silent empty plan.
        return 0

    # The sheet header is only the canonical `# Signals YYYY-MM-DD` H1.
    # Anything else before the first signal block is leaked model
    # narration (draft entries, deliberation) -- observed in a live
    # run where ~180 lines of deliberation preceded the sheet. Strip
    # it so plan receives only the sheet.
    h1 = next((line for line in header if SHEET_H1_RE.match(line)), None)
    preamble = sum(1 for line in header if line.strip() and line is not h1)
    if preamble:
        print(
            f"# filter_signals: stripped {preamble} non-sheet preamble line(s)",
            file=sys.stderr,
        )

    parts: list[str] = []
    if h1 is not None:
        parts.append(h1.strip())
    for lines in kept:
        parts.append("\n".join(lines).rstrip())
    sys.stdout.write("\n\n".join(parts) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
