"""The accuracy tool: blind sample, weighted estimates, honest intervals."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from jobpipe.models import RawPosting

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "accuracy.py"
spec = importlib.util.spec_from_file_location("accuracy", SCRIPT)
acc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acc)


def raw(title: str, *, url: str = "", location: str = "Austin, TX",
        source: str = "simplify-newgrad", company: str = "Acme") -> RawPosting:
    return RawPosting(
        source=source, company=company, title=title, location=location,
        apply_url=url or f"https://acme.test/{title}/{location}".replace(" ", "-"),
        term_default="new-grad",
    )


def stored(*raws: RawPosting, tier: int = 2) -> dict[str, dict]:
    return {
        r.normalize().id: {"tier": tier, "tier_source": "heuristic"} for r in raws
    }


def key(strata: dict[str, int], answers: dict[str, str], **notes) -> dict:
    return {
        "strata": {s: {"population": n} for s, n in strata.items()},
        "answers": {i: {"stratum": s, "split": "tune"} for i, s in answers.items()},
        "notes": {"merged_same_link": 0, "apart_same_link": 0, **notes},
    }


def test_a_rejected_job_is_sampled_so_recall_can_be_measured():
    kept, dropped = raw("Software Engineer"), raw("Lead Software Engineer")
    _, k = acc.sample([kept, dropped], stored(kept))
    assert k["strata"]["kept:tier2"]["population"] == 1
    assert k["strata"]["rejected:list:senior-level"]["population"] == 1


def test_a_senior_title_is_counted_but_not_labeled():
    items, k = acc.sample([raw("Senior Software Engineer")], {})
    assert k["strata"]["rejected:obvious"] == {"population": 1, "labeled": 0}
    assert items == []


@pytest.mark.parametrize("title, obvious", [
    ("Account Executive", True), ("Staff Software Engineer", True),
    ("Lead Software Engineer", False), ("Technical Support Engineer", False),
    ("AI Marketing Analyst", False), ("Marketing Manager Intern", False),
])
def test_only_clear_cut_rejections_skip_the_labeler(title, obvious):
    r = raw(title)
    assert acc.is_obvious(r, acc.rejection(r)) is obvious


def test_items_do_not_reveal_what_the_pipeline_decided():
    kept, dropped = raw("Software Engineer"), raw("Lead Software Engineer")
    items, _ = acc.sample([kept, dropped], stored(kept))
    text = json.dumps(items)
    for word in ("tier", "stratum", "senior-level", "rejected", "split", "simplify"):
        assert word not in text


def test_the_draw_ignores_feed_order():
    raws = [raw("Software Engineer", location=f"{c}, TX") for c in ("Austin", "Dallas", "Houston")]
    raws += [raw(f"Data Engineer {n}", company=f"Co{n}") for n in "abcdefgh"]
    assert acc.sample(raws, stored(*raws)) == acc.sample(raws[::-1], stored(*raws))


def test_each_hidden_listing_is_one_merged_pair():
    raws = [raw("Software Engineer", url=f"https://acme.test/{n}") for n in range(3)]
    _, k = acc.sample(raws, {})
    assert k["strata"]["merged"]["population"] == 2


@pytest.mark.parametrize("url", [
    "https://www.acme.test/en-US/jobs/1/apply?utm_source=x",
    "https://acme.test/jobs/1/application?embed=true",
    "https://acme.test/jobs/1/",
])
def test_the_same_link_in_other_clothes_needs_no_label(url):
    assert acc.canonical_url(url) == "acme.test/jobs/1"


def test_a_job_id_in_the_query_is_kept():
    assert acc.canonical_url("https://a.test/j?gh_jid=1") != acc.canonical_url(
        "https://a.test/j?gh_jid=2")


def test_recall_is_weighted_by_stratum_size():
    # 100 kept, all right. 1 of 2 sampled rejects is right, standing for 100.
    k = key({"kept:tier3": 100, "rejected:board:not-engineering": 100},
            {"a": "kept:tier3", "b": "rejected:board:not-engineering",
             "c": "rejected:board:not-engineering"})
    r = acc.measure(k, {
        "a": {"verdict": "eligible", "reach": "digest"},
        "b": {"verdict": "eligible", "reach": "skip"}, "c": {"verdict": "field"},
    })
    assert r["filter"]["precision"]["value"] == 1.0
    assert r["filter"]["recall"]["value"] == pytest.approx(100 / 150, abs=1e-3)


def test_no_misses_in_a_small_sample_is_not_certainty():
    k = key({"kept:tier3": 100, "rejected:board:not-engineering": 2000},
            {"a": "kept:tier3", **{f"r{n}": "rejected:board:not-engineering" for n in range(12)}})
    labels = {"a": {"verdict": "eligible"}, **{f"r{n}": {"verdict": "field"} for n in range(12)}}
    recall = acc.measure(k, labels)["filter"]["recall"]
    assert recall["value"] == 1.0
    assert recall["low"] < 0.5


def test_a_wrongly_disqualified_job_counts_against_recall():
    k = key({"kept:tier3": 10, "kept:disqualified": 10},
            {"a": "kept:tier3", "b": "kept:disqualified"})
    r = acc.measure(k, {i: {"verdict": "eligible"} for i in "ab"})
    assert r["filter"]["recall"]["value"] == 0.5


def test_shared_links_kept_apart_count_as_missed_duplicates():
    k = key({"merged": 10}, {"a": "merged"}, apart_same_link=10)
    r = acc.measure(k, {"a": {"verdict": "same"}})
    assert r["dedupe"]["recall_upper_bound"]["value"] == 0.5


def test_same_link_merges_count_as_duplicates_found():
    k = key({"merged": 10}, {"a": "merged"}, merged_same_link=30, apart_same_link=10)
    r = acc.measure(k, {"a": {"verdict": "same"}})
    assert r["dedupe"]["recall_upper_bound"]["value"] == 0.8
    assert r["dedupe"]["precision_same_opening"]["value"] == 1.0


def test_internships_are_a_miss_unless_asked_for():
    k = key({"kept:tier3": 10}, {"a": "kept:tier3", "b": "kept:tier3"})
    r = acc.measure(k, {"a": {"verdict": "eligible"}, "b": {"verdict": "intern"}})["filter"]
    assert r["precision"]["value"] == 0.5
    assert r["precision_with_internships"]["value"] == 1.0


def test_unsure_is_reported_and_left_out():
    k = key({"kept:tier3": 10}, {"a": "kept:tier3", "b": "kept:tier3"})
    r = acc.measure(k, {"a": {"verdict": "eligible"}, "b": {"verdict": "unsure"}})
    assert (r["labeled"], r["unsure"]) == (1, 1)


def test_an_unlabeled_split_gives_no_number():
    k = key({"kept:tier3": 10}, {"a": "kept:tier3"})
    assert acc.measure(k, {"a": {"verdict": "eligible"}}, "holdout")["filter"]["precision"] is None


def test_private_output_cannot_go_in_the_repo():
    with pytest.raises(SystemExit):
        acc.main(["report", str(acc.ROOT / "data")])
