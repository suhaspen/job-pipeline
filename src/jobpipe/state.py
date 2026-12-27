"""What a run has to remember that is not a posting.

Every CI run starts in an empty container and rebuilds its database from the
committed files. The export carries the postings; for a long time nothing
carried the rest, so three rules that span runs had no memory in production:

- **expiry** needs to know when a posting was *first* found missing. The clock
  restarted on every run, 48 hours never elapsed, and no job ever closed.
- **the hourly push cap** counts pushes made by earlier runs.
- **source health** compares a run with the median of the ones before it.

All three passed their tests, because the tests kept one database across runs.

It is a file of its own rather than extra fields on the export: absence is
bookkeeping about a posting, not a property of one, and changing the export
format races the live poll (ASSUMPTIONS G6). It is committed rather than kept
in `actions/cache` because an evicted cache would restart every clock silently.

One JSON object per line, in a fixed order, so it diffs like the export. Losing
it is safe: clocks restart and jobs stay open up to 48 hours longer.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jobpipe import export
from jobpipe.config import Config
from jobpipe.health import STALE_304_DAYS
from jobpipe.models import Tier, iso

# The longest look-back any reader has: the stale-304 check.
RUN_DAYS = STALE_304_DAYS + 1
# The cap looks back one hour. A day leaves room for late runs and debugging.
PUSH_HOURS = 24

# What health and the digest read. A whole report is ~4 KB, nearly all of it
# link counts and board warnings that data/run-report.json already has.
_RUN_FIELDS = ("run_id", "started_at", "duration_s", "tiers", "notifications")
_SOURCE_FIELDS = (
    "name", "ok", "raw_fetched", "new", "not_modified", "responding", "dated", "midnight",
)


@dataclass(slots=True)
class Restored:
    postings: int = 0
    absences: int = 0
    pushes: int = 0
    runs: int = 0
    unreadable: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def render(store: Any, *, now: datetime) -> str:
    records: list[dict[str, Any]] = [
        {"kind": "absent", "id": i, "since": since}
        for i, since in sorted(store.absences().items())
    ]
    records += [
        {"kind": "push", "id": r["posting_id"], "tier": r["tier"], "at": r["sent_at"]}
        for r in store.conn.execute(
            "SELECT posting_id, tier, sent_at FROM notifications "
            "WHERE sent_at >= ? ORDER BY sent_at, posting_id",
            (iso(now - timedelta(hours=PUSH_HOURS)),),
        )
    ]
    for report in store.runs(since=now - timedelta(days=RUN_DAYS)):
        records.append({
            "kind": "run",
            **{f: report.get(f) for f in _RUN_FIELDS},
            "sources": [
                {f: s.get(f) for f in _SOURCE_FIELDS} for s in report.get("sources", [])
            ],
        })
    return "".join(
        json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records
    )


def write(store: Any, path: Path, *, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(store, now=now), encoding="utf-8")


def restore(store: Any, path: Path) -> Restored:
    """Load the state file. A line that cannot be read is counted and skipped."""
    out = Restored()
    if not path.exists():
        return out
    absences: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            kind = record["kind"]
            if kind == "absent":
                datetime.fromisoformat(record["since"])
                absences.append((record["id"], record["since"]))
            elif kind == "push":
                store.record_notification(
                    record["id"], Tier(record["tier"]),
                    sent_at=datetime.fromisoformat(record["at"]),
                )
                out.pushes += 1
            elif kind == "run":
                store.record_run({k: v for k, v in record.items() if k != "kind"})
                out.runs += 1
        except (ValueError, KeyError, TypeError):
            out.unreadable += 1
    store.conn.executemany(
        "INSERT OR IGNORE INTO sightings(id, missed_runs, first_missed_at) VALUES (?,1,?)",
        absences,
    )
    out.absences = len(absences)
    return out


def hydrate(store: Any, cfg: Config) -> Restored | None:
    """Fill an empty database from the committed files.

    None when the database already has content, which then wins. Every command
    that may run in a fresh container has to come through here: the digest did
    not, and reported zero new postings every morning.
    """
    if store.recent(limit=1) or store.baseline_count():
        return None
    with store.transaction():
        postings = export.restore(store, cfg.export_path, cfg.baseline_path)
        out = restore(store, cfg.state_path)
    out.postings = postings
    return out if any(out.to_dict().values()) else None
