"""Replay the source-level expiry rule over this repo's own history.

    git fetch --unshallow; python scripts/replay_expiry.py

Every poll commits the export, so git holds what each run saw. This applies the
rule the pipeline used to have (a source that returned rows vouches for all of
its jobs) as if its clock had survived between runs, and counts how many jobs it
would have closed that were later listed again. A high share for `ats` against
the other sources is the 304 trap in ASSUMPTIONS H2. Takes about a minute.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from datetime import datetime, timedelta
from multiprocessing import Pool

ABSENT = timedelta(hours=48)
ROW = re.compile(
    r'^\{"id":"([^"]+)".*?"source":"([^"]+)".*?"last_seen_at":"([^"]+)"', re.MULTILINE
)


def show(commit: str, path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{commit}:{path}"], capture_output=True, text=True
    ).stdout


def observe(commit: str):
    """(started_at, {id: source} seen by that run, sources that returned rows)."""
    try:
        report = json.loads(show(commit, "data/run-report.json"))
    except ValueError:
        return None
    started = report["started_at"]
    seen = {
        m[1]: m[2] for m in ROW.finditer(show(commit, "data/postings.jsonl")) if m[3] >= started
    }
    answered = {
        s["name"] for s in report["sources"]
        if s["ok"] and not s["not_modified"] and s["fetched"] > 0
    }
    return started, seen, answered


def main() -> None:
    commits = subprocess.run(
        ["git", "log", "--reverse", "--format=%H", "--", "data/run-report.json"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    with Pool() as pool:
        runs = {r[0]: r for r in pool.imap(observe, commits, 8) if r}

    source: dict[str, str] = {}
    missed: dict[str, datetime] = {}
    closed: set[str] = set()
    expired, returned = Counter(), Counter()
    for started in sorted(runs):
        _, seen, answered = runs[started]
        now = datetime.fromisoformat(started)
        source.update(seen)
        for i in seen:
            missed.pop(i, None)
            if i in closed:
                closed.remove(i)
                returned[source[i]] += 1
        for i in source.keys() - seen.keys() - closed:
            if source[i] in answered and now - missed.setdefault(i, now) >= ABSENT:
                closed.add(i)
                expired[source[i]] += 1

    print(f"{len(runs)} runs, {min(runs)[:10]} to {max(runs)[:10]}")
    for name, n in expired.most_common():
        print(f"{name:<18} expired {n:>5}  listed again {returned[name]:>5}  {returned[name]/n:.0%}")


if __name__ == "__main__":
    main()
