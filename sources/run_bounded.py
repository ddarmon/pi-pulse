"""Run a pipeline subprocess under a wall-clock deadline, including child processes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys


def run(command: list[str], seconds: int) -> int:
    if seconds < 1:
        raise ValueError("deadline must be a positive integer in seconds")
    child = subprocess.Popen(command, start_new_session=True)

    def stop(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            os.killpg(child.pid, signal.SIGTERM)
            child.wait(timeout=3)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        if signum:
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        return child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        stop(None, None)
        print(f"Deadline exceeded after {seconds}s", file=sys.stderr)
        return 124


if __name__ == "__main__":
    sys.exit(run(sys.argv[2:], int(sys.argv[1])))
