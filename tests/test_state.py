"""Runs as CI runs them: a new container, and therefore a new database, each time.

The expiry rule, the hourly push cap and the health medians all had passing
tests while none of them worked in production, because every test kept one
database across runs. Here the database is deleted between runs, so only what
the workflow really carries over can make a test pass.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import pytest

from jobpipe import cli, state
from jobpipe.config import ATSCompany, Config
from jobpipe.httpcache import HttpCache
from jobpipe.linkcheck import LinkResult, LinkStatus
from jobpipe.models import Status, Tier
from jobpipe.runner import run
from jobpipe.sources.ats import ATSSource, board_url
from jobpipe.sources.speedyapply import FILES, RAW_BASE, SpeedyApplySource
from jobpipe.store import SqliteStore

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
ACME = ATSCompany(name="Acme", ats="greenhouse", token="acme")
BETA = ATSCompany(name="Beta", ats="greenhouse", token="beta")


class Response:
    def __init__(self, status, body="", etag=None):
        self.status_code = status
        self.content = body.encode()
        self.text = body
        self.headers = {"ETag": etag} if etag else {}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(str(self.status_code), response=self)


class Web:
    """A server that honours If-None-Match, so 304s come from the real client."""

    def __init__(self):
        self.pages: dict[str, str] = {}
        self.status: dict[str, int] = {}
        self.log: list[tuple[str, int]] = []

    def board(self, company, *titles):
        self.pages[board_url(company)] = json.dumps({"jobs": [
            {
                "title": t, "absolute_url": f"https://jobs.test/{company.token}/{i}",
                "location": {"name": "San Francisco, CA"}, "id": i,
                "first_published": T0.isoformat(),
            }
            for i, t in enumerate(titles)
        ]})

    def get(self, url, headers=None, timeout=None):
        status = self.status.get(url, 200)
        body = self.pages.get(url, "")
        etag = f'"{hash(body)}"'
        if status == 200 and (headers or {}).get("If-None-Match") == etag:
            status = 304
        self.log.append((url, status))
        return Response(status, body if status == 200 else "", etag if status == 200 else None)


@pytest.fixture
def web():
    return Web()


@pytest.fixture
def cfg(tmp_path):
    return Config(
        db_path=tmp_path / "t.db",
        http_cache_path=tmp_path / "http-cache.db",
        audit_dir=tmp_path / "audit",
        export_path=tmp_path / "postings.jsonl",
        baseline_path=tmp_path / "baseline.txt",
        index_path=tmp_path / "INDEX.md",
        index_by_score_path=tmp_path / "INDEX-by-score.md",
        companies=[ACME, BETA],
    )


@pytest.fixture
def poll(cfg, web, monkeypatch, tmp_path):
    """Run the pipeline in a fresh container, `hours` after T0."""
    monkeypatch.setattr(
        "jobpipe.runner.check_link",
        lambda url, **kw: LinkResult(LinkStatus.OK, url, 200, ""),
    )
    monkeypatch.setattr("jobpipe.sources.base.time.sleep", lambda s: None)

    def _poll(hours, sources=None, **kw):
        cfg.db_path.unlink(missing_ok=True)

        def build(c, http, only):
            http.session = web
            return sources(http) if sources else [ATSSource(http, cfg.companies)]

        monkeypatch.setattr("jobpipe.runner.build_sources", build)
        return run(cfg, report_path=tmp_path / "r.json", now=T0 + timedelta(hours=hours), **kw)

    return _poll


def statuses(cfg) -> dict[str, str]:
    rows = [json.loads(line) for line in cfg.export_path.read_text().splitlines()]
    return {f"{r['company']}: {r['title']}": r["status"] for r in rows}


SWE = "Software Engineer, New Grad"
ML = "Machine Learning Engineer, New Grad"


class TestExpiryAcrossContainers:
    def test_a_closed_job_expires_after_48_hours(self, cfg, web, poll):
        web.board(ACME, SWE, ML)
        web.board(BETA, SWE)
        poll(0)
        web.board(ACME, SWE)
        assert poll(1).absent == 1
        assert poll(48).expired == 0, "47 hours after the first miss"
        assert poll(50).expired == 1
        assert statuses(cfg) == {
            f"Acme: {SWE}": "new", f"Acme: {ML}": "expired", f"Beta: {SWE}": "new",
        }

    def test_a_board_answering_304_keeps_its_jobs_open(self, cfg, web, poll):
        """Beta changes every run and Acme never does. Judged as one source,
        `ats` succeeded without listing Acme's job, which reads as closed."""
        web.board(ACME, SWE)
        for hours in range(0, 200, 20):
            web.board(BETA, SWE, *[f"{ML} {hours}"])
            poll(hours)
        assert web.log.count((board_url(ACME), 304)) == 9
        assert statuses(cfg)[f"Acme: {SWE}"] == "new"

    def test_a_304_still_counts_against_a_job_the_board_already_dropped(self, cfg, web, poll):
        web.board(ACME, SWE, ML)
        poll(0)
        web.board(ACME, SWE)
        poll(1)
        poll(25)
        assert poll(50).expired == 1
        assert web.log[-2:][0] == (board_url(ACME), 304)

    @pytest.mark.parametrize("status", [403, 500, 429])
    def test_a_failing_board_keeps_its_jobs_open(self, cfg, web, poll, status):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        poll(0)
        web.status[board_url(ACME)] = status
        for hours in (1, 30, 60):
            poll(hours)
        assert statuses(cfg)[f"Acme: {SWE}"] == "new"

    def test_a_failing_board_is_recognised_without_the_cache(self, cfg, web, poll):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        poll(0)
        web.status[board_url(ACME)] = 500
        for hours in (1, 30, 60):
            cfg.http_cache_path.unlink()
            poll(hours)
        assert statuses(cfg)[f"Acme: {SWE}"] == "new"

    def test_a_board_that_no_longer_exists_closes_its_jobs(self, cfg, web, poll):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        poll(0)
        web.status[board_url(ACME)] = 404
        poll(1)
        poll(50)
        assert statuses(cfg) == {f"Acme: {SWE}": "expired", f"Beta: {SWE}": "new"}

    def test_an_empty_board_closes_its_jobs_but_a_malformed_one_does_not(self, cfg, web, poll):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        gamma = ATSCompany(name="Gamma", ats="greenhouse", token="gamma")
        web.board(gamma, SWE)
        cfg.companies.append(gamma)
        poll(0)
        web.board(ACME)
        web.pages[board_url(BETA)] = '{"message": "maintenance"}'
        poll(1)
        poll(50)
        assert statuses(cfg) == {
            f"Acme: {SWE}": "expired", f"Beta: {SWE}": "new", f"Gamma: {SWE}": "new",
        }

    def test_one_miss_then_an_outage_is_not_enough(self, cfg, web, poll):
        """48 hours of wall clock is not 48 hours of evidence."""
        web.board(ACME, SWE, ML)
        web.board(BETA, SWE)
        poll(0)
        web.board(ACME, SWE)
        poll(1)
        web.status = {board_url(ACME): 500, board_url(BETA): 500}
        assert poll(60).expired == 0

    def test_a_relisted_job_reopens_without_a_second_push(self, cfg, web, poll):
        web.board(ACME, SWE, ML)
        poll(0)
        web.board(ACME, SWE)
        poll(1)
        poll(50)
        assert statuses(cfg)[f"Acme: {ML}"] == "expired"
        web.board(ACME, SWE, ML)
        report = poll(51)
        assert (report.reopened, report.total_new) == (1, 0)
        assert statuses(cfg)[f"Acme: {ML}"] == "new"

    def test_a_dead_link_is_not_reopened_by_the_feed(self, store):
        from tests.test_store import make

        dead, gone = make(company="Dead"), make(company="Gone")
        store.upsert([dead, gone])
        store.set_link_status(dead.id, "dead", None)
        for p in (dead, gone):
            store.set_status(p.id, Status.EXPIRED)
        assert store.reopen([dead.id, gone.id]) == [gone.id]

    def test_an_unchanged_speedyapply_file_keeps_its_jobs_open(self, cfg, web, poll):
        """Two files behind one source: the same trap as the boards."""
        new_grad, interns = (RAW_BASE.format(repo="r", path=p) for p, _ in FILES)

        def table(*titles):
            rows = "".join(
                f'| Acme | {t} | Remote | <a href="https://jobs.test/{t}">Apply</a> | 1d |\n'
                for t in titles
            )
            return "| Company | Position | Location | Posting | Age |\n|---|---|---|---|---|\n" + rows

        def sources(http):
            return [SpeedyApplySource(http, "r", "speedyapply-swe")]

        web.pages[new_grad] = table(SWE)
        for hours in (0, 1, 50):
            web.pages[interns] = table("Software Engineer Intern", f"{ML} {hours}")
            poll(hours, sources)
        assert statuses(cfg)[f"Acme: {SWE}"] == "new"


class TestHttpCacheListing:
    def test_a_cache_from_before_listings_forces_a_full_fetch(self, cfg, web, poll):
        """The first run after the upgrade: validators, but no ids behind them."""
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        poll(0)
        import sqlite3

        with sqlite3.connect(cfg.http_cache_path) as db:
            db.execute("CREATE TABLE old AS SELECT url, etag, last_modified, fetched_at FROM http_cache")
            db.execute("DROP TABLE http_cache")
            db.execute("ALTER TABLE old RENAME TO http_cache")
            db.execute("CREATE UNIQUE INDEX u ON http_cache(url)")
        web.log.clear()
        poll(1)
        assert [s for _, s in web.log] == [200, 200]
        poll(2)
        assert [s for _, s in web.log[2:]] == [304, 304]

    def test_changed_key_rules_force_a_full_fetch(self, cfg, web, poll, monkeypatch):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        poll(0)
        web.log.clear()
        monkeypatch.setattr("jobpipe.runner.rules_version", lambda: "edited")
        poll(1)
        assert [s for _, s in web.log] == [200, 200]

    def test_a_new_body_discards_the_old_listing(self, tmp_path):
        cache = HttpCache(tmp_path / "h.db")
        cache.set_cache_validators("u", "a", None)
        cache.record_listing("u", ["1"], "v")
        assert cache.listing("u") == {"1"}
        cache.set_cache_validators("u", "b", None)
        assert cache.listing("u") is None
        assert cache.forget_unlisted("v") == 1
        assert cache.get_cache_validators("u") == (None, None)
        cache.close()

    def test_an_empty_listing_is_known_to_be_empty(self, tmp_path):
        cache = HttpCache(tmp_path / "h.db")
        cache.set_cache_validators("u", "a", None)
        cache.record_listing("u", [], "v")
        assert cache.listing("u") == set()
        cache.close()


class TestStateFile:
    def test_pushes_and_runs_survive_a_new_container(self, cfg, web, poll):
        web.board(ACME, SWE)
        for hours in range(3):
            poll(hours)
        with SqliteStore(cfg.db_path) as store:
            store.record_notification("x", Tier.INTERRUPTING, sent_at=T0 + timedelta(hours=2))
            state.write(store, cfg.state_path, now=T0 + timedelta(hours=2))
        with SqliteStore(":memory:") as fresh:
            state.hydrate(fresh, cfg)
            assert fresh.notifications_since(T0 + timedelta(hours=1), tier=Tier.INTERRUPTING) == 1
            assert len(fresh.runs()) == 3

    def test_a_volume_collapse_is_noticed(self, cfg, web, poll):
        web.board(ACME, SWE)
        web.board(BETA, SWE)
        for hours in range(3):
            poll(hours)
        web.status = {board_url(ACME): 404, board_url(BETA): 404}
        assert any("source may be broken" in w or "trailing median" in w
                   for w in poll(3).warnings)

    def test_old_pushes_and_runs_are_dropped(self, store, tmp_path):
        store.record_notification("old", Tier.INTERRUPTING, sent_at=T0 - timedelta(days=2))
        store.record_run({"run_id": "old", "started_at": (T0 - timedelta(days=9)).isoformat()})
        assert state.render(store, now=T0) == ""

    def test_round_trip_is_byte_identical(self, cfg, web, poll):
        web.board(ACME, SWE, ML)
        poll(0)
        web.board(ACME, SWE)
        poll(1)
        text = cfg.state_path.read_text()
        assert '"kind":"absent"' in text
        with SqliteStore(":memory:") as fresh:
            state.hydrate(fresh, cfg)
            assert state.render(fresh, now=T0 + timedelta(hours=1)) == text

    def test_a_damaged_file_restarts_clocks_instead_of_stopping_the_run(self, cfg, web, poll):
        web.board(ACME, SWE, ML)
        poll(0)
        web.board(ACME, SWE)
        poll(1)
        lines = cfg.state_path.read_text().splitlines()
        cfg.state_path.write_text("\n".join(['<<<<<<< HEAD', '{"kind":"absent"}', *lines[1:]]))
        report = poll(50)
        assert report.expired == 0
        assert any("2 unreadable" in w for w in report.warnings)

    def test_dry_run_writes_no_state(self, cfg, web, poll):
        web.board(ACME, SWE)
        cfg.dry_run = True
        poll(0)
        assert not cfg.state_path.exists()


class TestDigestInAFreshContainer:
    @pytest.fixture
    def digest(self, cfg, monkeypatch, capsys):
        monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
        # The digest looks back from now, and T0 is fixed.
        monkeypatch.setattr("jobpipe.models.utcnow", lambda: T0 + timedelta(hours=3))

        def _digest():
            code = cli._cmd_digest(argparse.Namespace(hours=24, limit=12, stdout=True))
            return code, capsys.readouterr()

        return _digest

    def test_it_reports_postings_from_the_committed_export(self, cfg, web, poll, digest):
        web.board(ACME, SWE, ML)
        poll(0)
        # `first_seen_at` is stamped from the real clock; pin it to the run's.
        rows = [json.loads(line) for line in cfg.export_path.read_text().splitlines()]
        for r in rows:
            r["first_seen_at"] = T0.isoformat()
        cfg.export_path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        cfg.db_path.unlink()

        code, out = digest()
        assert code == 0
        assert "2 new in the last 24h" in out.out
        assert not cfg.db_path.exists(), "a read-only command left a database behind"

    def test_an_empty_record_is_an_error_not_a_quiet_day(self, cfg, digest, monkeypatch):
        cfg.digest_healthcheck_url = "https://hc.test/x"
        monkeypatch.setattr(
            "jobpipe.notify.ping_healthcheck", lambda url: pytest.fail("pinged healthy")
        )
        code, out = digest()
        assert code == 1
        assert "no postings" in out.err
