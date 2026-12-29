"""The README figures: reproducible, stamped, and checkable without live data."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "readme_metrics.py"
spec = importlib.util.spec_from_file_location("readme_metrics", SCRIPT)
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)

# Thursday to the Wednesday after next: seven complete weekdays, Friday to Tuesday.
START = datetime(2026, 9, 3, 18, 0, tzinfo=timezone.utc)
DAYS = 13


def _git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(repo),
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
    }
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout


def _report(when: datetime, duration: float) -> str:
    return json.dumps({
        "run_id": when.strftime("%Y%m%dT%H%M%SZ"),
        "started_at": when.isoformat(),
        "duration_s": duration,
        "sources": [
            {"name": "feed", "raw_fetched": 10, "not_modified": False, "warnings": []},
            {"name": "ats", "raw_fetched": 90, "units": 3, "responding": 1, "warnings": [
                "2 board(s) returned 404/403 - token likely wrong or the company moved "
                "ATS: Acme (lever:acme), Beta Co (ashby:beta)"
            ]},
        ],
        "notifications": {"sent": 1},
        "scorer": {"calls": 0, "heuristic_only": 2},
        "expired": 0,
        "warnings": [],
    })


def _commit(repo: Path, message: str, when: datetime, files: dict[str, str]) -> None:
    for name, body in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message, when=when)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    cron = 'on:\n  schedule:\n    - cron: "0 9,12 * * 1-5"\n'
    _commit(root, "code", START - timedelta(days=5), {
        ".github/workflows/poll.yml": cron,
        "tests/test_a.py": "def test_one(): pass\ndef test_two(): pass\n",
        "README.md": f"intro\n{rm.BEGIN}\n{rm.END}\noutro\n",
        "docs/.keep": "",
        # A development run, committed by hand. Must not count as production.
        "data/run-report.json": _report(START - timedelta(days=5), 9999),
    })
    for n in range(DAYS):
        when = START + timedelta(days=n)
        rows = [
            {"status": "new", "term": "new-grad", "tier_source": "heuristic"},
            {"status": "notified", "term": "new-grad", "tier_source": "heuristic"},
            {"status": "expired", "term": "unknown", "tier_source": "heuristic"},
            {"status": "skipped", "term": "unknown", "tier_source": "heuristic"},
        ]
        _commit(root, f"poll: {when:%Y-%m-%dT%H:%MZ}", when, {
            "data/run-report.json": _report(when, 60 + n),
            "data/postings.jsonl": "".join(json.dumps(r) + "\n" for r in rows),
        })
    return root


def _metrics(repo: Path) -> dict:
    assert rm.main([], root=repo) == 0
    return json.loads((repo / "docs/metrics.json").read_text())["metrics"]


def test_measures_production_runs_only(repo):
    m = _metrics(repo)
    assert m["runs"]["count"] == DAYS
    assert (m["runs"]["median_s"], m["runs"]["p90_s"]) == (66, 71)
    assert (m["postings"]["stored"], m["postings"]["open"]) == (4, 2)
    assert m["sources"]["boards_failing"] == ["Acme", "Beta Co"]
    assert m["outcomes"]["pushes_sent"] == DAYS
    assert m["tests"]["count"] == 2


def test_delivery_counts_complete_weekdays_only(repo):
    recent = _metrics(repo)["delivery"]["recent"]
    # One run on each day against two asked for. The first and last day are partial.
    assert (recent["from"], recent["to"]) == ("2026-09-04", "2026-09-14")
    assert (recent["weekdays"], recent["delivered"], recent["scheduled"]) == (7, 7, 14)


def test_running_twice_changes_nothing_even_after_committing(repo):
    paths = [repo / "docs/metrics.json", repo / "README.md"]
    _metrics(repo)
    first = [p.read_bytes() for p in paths]
    _metrics(repo)
    assert [p.read_bytes() for p in paths] == first
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "refresh metrics")
    _metrics(repo)
    assert [p.read_bytes() for p in paths] == first


def test_check_ignores_new_data_but_catches_a_hand_edit(repo, capsys):
    _metrics(repo)
    _commit(repo, "poll: later", START + timedelta(days=30),
            {"data/run-report.json": _report(START + timedelta(days=30), 5)})
    assert rm.main(["--check"], root=repo) == 0

    readme = repo / "README.md"
    readme.write_text(readme.read_text().replace("**2**", "**3**"))
    assert rm.main(["--check"], root=repo) == 1
    assert "do not match" in capsys.readouterr().err


def test_refuses_to_stamp_uncommitted_code(repo, capsys):
    (repo / "tests/test_a.py").write_text("def test_one(): pass\n")
    assert rm.main([], root=repo) == 1
    assert "commit these first" in capsys.readouterr().err


def test_a_missing_marker_is_an_error(repo, capsys):
    (repo / "README.md").write_text("no markers\n")
    assert rm.main([], root=repo) == 1
    assert "marker" in capsys.readouterr().err


def test_slots_match_the_real_schedule():
    """37 a weekday and 6 a weekend day, the total test_workflows.py pins."""
    crons = rm.poll_crons((rm.ROOT / rm.POLL).read_text(encoding="utf-8"))
    monday = date(2026, 9, 7)
    week = sum(rm.slots_on(crons, monday + timedelta(days=n)) for n in range(7))
    assert week == (16 + 18 + 1 + 2) * 5 + 6 * 2
