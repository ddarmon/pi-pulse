"""Print the provider error that ended a Pi session, if any.

`pi -p` can exit 0 with empty stdout and stderr when the provider rejects a
request; the message is recorded only in the session file.

Usage: session_error.py SESSION_DIR SINCE_EPOCH
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def session_error(directory: Path, since: float) -> str:
    files = [(p.stat().st_mtime, p) for p in directory.rglob("*.jsonl")]
    files = [f for f in files if f[0] >= since]
    if not files:
        return ""
    error = ""
    with max(files)[1].open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                message = json.loads(line).get("message") or {}
            except (ValueError, AttributeError):
                continue
            if message.get("role") == "assistant":
                failed = message.get("stopReason") == "error"
                error = str(message.get("errorMessage") or "unknown provider error") if failed else ""
    return " ".join(error.split())


if __name__ == "__main__":
    print(session_error(Path(sys.argv[1]), float(sys.argv[2])))
