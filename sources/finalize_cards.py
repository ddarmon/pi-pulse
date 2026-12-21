#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["markdown>=3.5"]
# ///
"""Check expanded cards against the manifest before assembly and label their evidence."""

from __future__ import annotations

import argparse
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from render_html import render_with_markdown, render_with_pandoc, sanitize_html

TAG = re.compile(r"(?:\s*\((?:tracked|adjacent|bridge|follow-up(?: of [^)]+)?)\))+$", re.I)
LABEL = re.compile(r"^\*Evidence: (?:Source page|arXiv abstract|Search snippets)\*\s+")


class CardLinks(HTMLParser):
    """Track actual links, so quoted code and images cannot serve as citations."""

    def __init__(self):
        super().__init__()
        self.headings = []
        self.paragraph = 0
        self.in_paragraph = False
        self.links = []

    def handle_starttag(self, tag, attrs):
        if re.fullmatch("h[1-6]", tag):
            self.headings.append(tag)
        elif tag == "p":
            self.paragraph += 1
            self.in_paragraph = True
        elif tag == "a":
            self.links.append((self.paragraph if self.in_paragraph else None, dict(attrs).get("href")))

    def handle_endtag(self, tag):
        if tag == "p":
            self.in_paragraph = False


def evidence(url: str, mode: str) -> str:
    if mode == "search-fallback":
        return "Search snippets"
    if mode != "fetch":
        raise ValueError("missing or unknown grounding")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    if (host == "arxiv.org" or host.endswith(".arxiv.org")) and parsed.path.startswith("/abs/"):
        return "arXiv abstract"
    return "Source page"


def finalize(text: str, tag: str, url: str, mode: str) -> str:
    heading, _, prose = text.strip().partition("\n")
    title = TAG.sub("", heading.removeprefix("## ")).strip()
    if not heading.startswith("## ") or not title or title == "Dropped from this run":
        raise ValueError("invalid heading")
    category = tag.split(" of ")[0]
    heading = "## " + title + ("" if category == "tracked" else f" ({category})")
    prose = LABEL.sub("", prose.strip())  # Allow a second pass over a finalized card.
    card = f"{heading}\n\n*Evidence: {evidence(url, mode)}*\n\n{prose}\n"
    if re.search(r"(?im)^\s*\*?Evidence:", prose):
        raise ValueError("unexpected evidence label")
    destination = f"]({url})"
    if destination not in card or re.search(r"https?://", card.replace(destination, "", 1), re.I):
        raise ValueError("expected one inline source URL")
    if re.search(r"\[\s*\]\(", card):
        raise ValueError("empty link text")

    rendered = render_with_pandoc(card)
    if rendered is None:
        rendered = render_with_markdown(card)
    parsed = CardLinks()
    parsed.feed(sanitize_html(rendered))
    parsed.close()
    # The evidence label occupies the first rendered paragraph.
    if parsed.headings != ["h2"] or parsed.links != [(2, url)]:
        raise ValueError("expected one heading and one committed link in paragraph 1")
    return card


def finalize_all(root: Path) -> None:
    for row in (root / "manifest.tsv").read_text().splitlines():
        slot, tag, url = row.split("\t")
        directory = root / slot
        body = directory / "body.md"
        if not body.exists():
            continue
        try:
            text = body.read_text()
            if "DROPPED slot=" in text:
                continue  # Preserve model drop reasons for assembly and failure accounting.
            grounding = directory / "grounding"
            mode = grounding.read_text().strip() if grounding.exists() else ""
            result = finalize(text, tag, url, mode)
        except ValueError as error:
            body.replace(directory / "rejected.md")
            with (directory / "err.log").open("a") as log:
                print(f"\nDROPPED slot={slot} reason=invalid-card {error}", file=log)
        else:
            body.write_text(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expand", type=Path)
    finalize_all(parser.parse_args().expand)
