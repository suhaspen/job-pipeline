#!/usr/bin/env python3
"""Measure how often the pipeline is right, against hand labels.

    python tools/accuracy.py snapshot DIR    save every raw row the sources list now
    python tools/accuracy.py draw DIR        draw the sample from that snapshot
    python tools/accuracy.py report DIR      score the pipeline against labels.json

Three questions, one sample:

    filter   Of the jobs it keeps, how many are entry-level technical jobs, and
             how many of those does it throw away?
    dedupe   When it folds two listings into one, are they the same opening, and
             how many duplicates does it leave behind?
    tiers    Do alerts go to the jobs worth an alert?

How the sample stays honest:

- It is drawn from the raw feeds before filtering, not from stored jobs, so jobs
  the filter threw away can be counted. Recall is impossible without them.
- It is stratified. Rejected jobs outnumber kept ones about four to one and tier 1
  is under 1%, so a plain random sample would say little about either. Every
  estimate is weighted back to the size of its stratum.
- `items.json` is what the labeler sees. The pipeline's own answer is only in
  `key.json`, so it cannot steer a label.
- Half of each stratum is marked `holdout`. Rules may be tuned on the other half.

DIR is private: labels include personal preferences, and this repo is public.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import random
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlsplit

from jobpipe.models import Posting, RawPosting
from jobpipe.triage import discipline, prefilter

ROOT = Path(__file__).resolve().parents[1]
SEED = 20261227
DRAWS = 20_000

# --- snapshot ----------------------------------------------------------------


def _row(raw: RawPosting) -> dict[str, Any]:
    return {
        "source": raw.source, "company": raw.company, "title": raw.title,
        "apply_url": raw.apply_url, "location": raw.location,
        "term_default": raw.term_default, "remote_hint": raw.remote_hint,
        "description": raw.description, "raw": raw.raw,
        "posted_at": raw.posted_at.isoformat() if raw.posted_at else None,
    }


def _raw(row: dict[str, Any]) -> RawPosting:
    posted = row["posted_at"]
    return RawPosting(**{
        **row, "posted_at": datetime.fromisoformat(posted) if posted else None,
    })


def snapshot(out: Path) -> None:
    from jobpipe.config import load_config
    from jobpipe.sources import ats, simplify, speedyapply
    from jobpipe.sources.base import HttpClient

    http = HttpClient()
    sources = [
        simplify.SimplifySource(http), speedyapply.swe_source(http),
        speedyapply.ai_source(http),
        ats.ATSSource(http, load_config().companies),
    ]
    meta: dict[str, Any] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "commit": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip(),
        "sources": {},
    }
    out.mkdir(parents=True, exist_ok=True)
    with gzip.open(out / "snapshot.jsonl.gz", "wt", encoding="utf-8") as handle:
        for source in sources:
            rows = source.fetch()
            for raw in rows:
                handle.write(json.dumps(_row(raw), ensure_ascii=False) + "\n")
            meta["sources"][source.name] = {
                "rows": len(rows), "errors": len(source.stats.errors),
                "warnings": source.stats.warnings,
            }
    _write(out / "snapshot.json", meta)
    print(json.dumps(meta["sources"], indent=2))


# --- strata ------------------------------------------------------------------

# Rejections nobody needs to label: the title names a senior level, or names a
# job outside engineering and has no technical word at all. "Account Executive"
# and "Senior Engineer" are 8 in 10 rejections, and labeling them would spend the
# sample on questions with known answers. They count as correct rejections, which
# is an assumption: a job wrongly dropped behind such a title is not measured.
_SENIOR = re.compile(
    r"\b(senior|sr|staff|principal|distinguished|director|vp|vice president|head of|manager)\b",
    re.I,
)
_WRONG_FIELD = {"non-engineering-function", "not-engineering"}


def rejection(raw: RawPosting) -> str | None:
    """Why the pipeline drops this row, or None if it keeps it."""
    level = prefilter.evaluate(raw, strict=raw.source == "ats")
    if not level.keep:
        return level.reason
    field = discipline.evaluate(raw)
    return None if field.keep else "discipline"


def is_obvious(raw: RawPosting, reason: str) -> bool:
    if prefilter._EARLY_RE.search(prefilter._basic(raw.title)):
        return False
    if _SENIOR.search(raw.title):
        return True
    words = prefilter._basic(raw.title)
    return reason in _WRONG_FIELD and not (
        discipline._TECH.search(words) or discipline._WEAK.search(words)
    )


def rejected_stratum(raw: RawPosting, reason: str) -> str:
    if is_obvious(raw, reason):
        return "rejected:obvious"
    feed = "board" if raw.source == "ats" else "list"
    return f"rejected:{feed}:{reason}"


def kept_stratum(stored: dict[str, Any]) -> str:
    if stored["tier_source"] == "disqualified":
        return "kept:disqualified"
    return f"kept:tier{stored['tier']}"


# How many to label from each stratum. Strata not named here get DEFAULT_REJECTED.
QUOTA = {
    "kept:tier1": 30, "kept:tier2": 35, "kept:tier3": 40, "kept:disqualified": 10,
    "rejected:obvious": 0,
    "rejected:board:unleveled-no-early-signal": 30,
    "rejected:board:experience-required": 12,
    "rejected:board:senior-level": 12,
    "rejected:list:senior-level": 5,
    "rejected:board:non-engineering-function": 8,
    "rejected:board:not-engineering": 12,
    "rejected:list:not-engineering": 12,
    "merged": 40,
    "apart:same-title": 20, "apart:similar-title": 30,
}
DEFAULT_REJECTED = 5

# --- duplicate candidates ----------------------------------------------------

_TRACKING = re.compile(r"^(utm_\w+|ref|gh_src|src|source|lever-source|embed|iisn?)$", re.I)


def canonical_url(url: str) -> str:
    """The link without tracking, locale or a trailing "apply" step."""
    parts = urlsplit(url)
    query = "&".join(sorted(
        f"{k}={v}" for k, v in parse_qsl(parts.query) if not _TRACKING.match(k)
    ))
    path = re.sub(r"/(apply|application)/?$", "", parts.path.rstrip("/"), flags=re.I)
    path = re.sub(r"/[a-z]{2}-[a-z]{2}(?=/)", "", path, count=1, flags=re.I)
    host = parts.netloc.lower().removeprefix("www.")
    return f"{host}{path.lower()}" + (f"?{query}" if query else "")


def _similar(a: str, b: str) -> bool:
    x, y = set(a.split()), set(b.split())
    return bool(x and y) and len(x & y) / len(x | y) >= 0.6


Kept = list[tuple[RawPosting, Posting]]


def duplicate_pairs(kept: Kept) -> tuple[dict[str, list[tuple]], dict[str, int]]:
    """Pairs to label, and the pairs a shared link settles without a label.

    `merged` has one pair per listing the pipeline folded into another, so its
    size is the number of listings hidden. The `apart` strata are pairs it kept
    separate that look alike: same company, and either the same title elsewhere
    or a similar title in the same place. A duplicate outside them is not
    counted, so dedupe recall is an upper bound.
    """
    by_id: dict[str, dict[str, tuple]] = defaultdict(dict)
    by_url: dict[str, set[str]] = defaultdict(set)
    for raw, posting in kept:
        url = canonical_url(raw.apply_url)
        by_id[posting.id].setdefault(url, (raw, posting))
        by_url[url].add(posting.id)

    pairs: dict[str, list[tuple]] = defaultdict(list)
    for listings in by_id.values():
        first, *others = listings.values()
        pairs["merged"] += [(first, other) for other in others]

    linked = {
        frozenset(pair) for ids in by_url.values() for pair in combinations(sorted(ids), 2)
    }
    by_company: dict[str, list[tuple]] = defaultdict(list)
    for listings in by_id.values():
        entry = next(iter(listings.values()))
        by_company[entry[1].company_norm].append(entry)
    for entries in by_company.values():
        for a, b in combinations(entries, 2):
            p, q = a[1], b[1]
            if frozenset((p.id, q.id)) in linked:
                continue
            if p.title_norm == q.title_norm:
                pairs["apart:same-title"].append((a, b))
            elif p.location_norm == q.location_norm and _similar(p.title_norm, q.title_norm):
                pairs["apart:similar-title"].append((a, b))
    settled = {
        "merged_same_link": len(kept) - sum(len(v) for v in by_id.values()),
        "apart_same_link": len(linked),
    }
    return pairs, settled


# --- draw --------------------------------------------------------------------


def _face(raw: RawPosting) -> dict[str, Any]:
    """What a labeler sees of one listing. Nothing the pipeline decided."""
    extra = raw.raw or {}
    return {
        "company": raw.company, "title": raw.title,
        "location": "; ".join(extra.get("all_locations") or []) or raw.location or "Not stated",
        "url": raw.apply_url,
        "degrees": extra.get("degrees") or [],
        "posted": raw.posted_at.date().isoformat() if raw.posted_at else None,
        "text": raw.description or "",
    }


def draw(out: Path, seed: int = SEED) -> None:
    with gzip.open(out / "snapshot.jsonl.gz", "rt", encoding="utf-8") as handle:
        raws = [_raw(json.loads(line)) for line in handle]
    meta = json.loads((out / "snapshot.json").read_text())
    stored = {
        row["id"]: row for row in map(
            json.loads, (ROOT / "data/postings.jsonl").read_text(encoding="utf-8").splitlines()
        )
    }
    items, key = sample(raws, stored, seed)
    key["snapshot"] = meta
    _write(out / "items.json", items)
    _write(out / "key.json", key)
    print(f"{len(items)} items")
    for name, stratum in sorted(key["strata"].items()):
        print(f"  {name:45} {stratum['labeled']:>4} of {stratum['population']}")
    print(json.dumps(key["notes"], indent=2))


def sample(
    raws: list[RawPosting], stored: dict[str, dict], seed: int = SEED
) -> tuple[list[dict], dict[str, Any]]:
    # Feed order must not change the draw.
    raws = sorted(raws, key=lambda r: (r.apply_url, r.title, r.location or "", r.source))
    kept: Kept = []
    rejected: dict[str, tuple[RawPosting, str]] = {}
    for raw in raws:
        posting = raw.normalize()
        reason = rejection(raw)
        if reason is None:
            kept.append((raw, posting))
        else:
            rejected.setdefault(posting.id, (raw, rejected_stratum(raw, reason)))
    kept_ids = {posting.id for _, posting in kept}

    groups: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    seen: set[str] = set()
    for raw, posting in kept:
        # Not stored means suppressed by the cutover baseline, or listed since
        # the last poll. Either way it never got a tier.
        if posting.id in stored and posting.id not in seen:
            seen.add(posting.id)
            groups[kept_stratum(stored[posting.id])].append((posting.id, raw))
    for pid, (raw, stratum) in rejected.items():
        # Kept from another feed: the reader did not miss it.
        if pid not in kept_ids:
            groups[stratum].append((pid, raw))
    pairs, settled = duplicate_pairs(kept)
    for stratum, members in pairs.items():
        for a, b in members:
            groups[stratum].append((f"{_key(a[0])}~{_key(b[0])}", (a[0], b[0])))

    items: list[dict] = []
    answers: dict[str, dict] = {}
    strata: dict[str, dict] = {}
    for stratum, members in sorted(groups.items()):
        members.sort(key=lambda m: m[0])
        quota = QUOTA.get(stratum, DEFAULT_REJECTED)
        rng = random.Random(f"{seed}:{stratum}")
        picked = rng.sample(members, min(quota, len(members)))
        strata[stratum] = {"population": len(members), "labeled": len(picked)}
        for n, (ref, member) in enumerate(picked):
            item_id = hashlib.sha256(f"{seed}:{stratum}:{ref}".encode()).hexdigest()[:10]
            if isinstance(member, tuple):
                items.append({"id": item_id, "kind": "pair",
                              "a": _face(member[0]), "b": _face(member[1])})
            else:
                items.append({"id": item_id, "kind": "job", "a": _face(member)})
            answers[item_id] = {
                "stratum": stratum, "ref": ref, "split": "holdout" if n % 2 else "tune",
            }
    random.Random(seed).shuffle(items)  # order must not hint at the stratum
    return items, {
        "seed": seed, "strata": strata, "answers": answers,
        "notes": {**settled, "kept_not_stored": len(kept_ids - stored.keys())},
    }


def _key(raw: RawPosting) -> str:
    return hashlib.sha256(raw.apply_url.encode()).hexdigest()[:12]


# --- report ------------------------------------------------------------------


class Estimate:
    """Share of each stratum with a label, with uncertainty.

    The interval draws each stratum's share from its Jeffreys posterior,
    Beta(x + 1/2, n - x + 1/2), and recomputes the metric. A bootstrap would call
    0 of 12 certain; this does not, which matters when 12 stand for 2,000.
    """

    def __init__(self, counts: dict[str, tuple[int, int]], population: dict[str, int]):
        self.counts = {s: c for s, c in counts.items() if c[1]}
        self.population = population

    def _total(self, strata: Iterable[str], rng: random.Random | None) -> dict[str, float]:
        out = {}
        for s in strata:
            if s not in self.counts:
                continue
            x, n = self.counts[s]
            share = x / n if rng is None else rng.betavariate(x + 0.5, n - x + 0.5)
            out[s] = share * self.population[s]
        return out

    def ratio(self, top: list[str], bottom: list[str], *, of_hits: bool,
              sure: float = 0, sure_missed: float = 0) -> dict[str, Any] | None:
        """hits(top) over population(bottom), or over hits(bottom) if `of_hits`.

        `sure` counts hits known without a label, on both sides of the ratio;
        `sure_missed` counts them only below the line.
        """
        used = [s for s in bottom if s in self.counts]
        if not used:
            return None

        def once(rng: random.Random | None) -> float | None:
            totals = self._total(used, rng)
            hits = sum(totals.get(s, 0) for s in top) + sure
            whole = (sum(totals.values()) if of_hits
                     else sum(self.population[s] for s in used)) + sure + sure_missed
            return hits / whole if whole else None

        point = once(None)
        if point is None:
            return None
        rng = random.Random(SEED)
        draws = sorted(v for v in (once(rng) for _ in range(DRAWS)) if v is not None)
        return {
            "value": round(point, 4),
            "low": round(draws[int(0.025 * len(draws))], 4),
            "high": round(draws[int(0.975 * len(draws)) - 1], 4),
            "labels": sum(self.counts[s][1] for s in used),
        }


def measure(key: dict[str, Any], labels: dict[str, dict], split: str = "all") -> dict[str, Any]:
    population = {s: v["population"] for s, v in key["strata"].items()}
    marks: dict[str, list[dict]] = defaultdict(list)
    skipped = 0
    for item_id, answer in key["answers"].items():
        label = labels.get(item_id)
        if split not in ("all", answer["split"]) or not label:
            continue
        if label["verdict"] == "unsure":
            skipped += 1
            continue
        marks[answer["stratum"]].append(label)

    def tally(test) -> Estimate:
        return Estimate(
            {s: (sum(map(test, ls)), len(ls)) for s, ls in marks.items()}, population
        )

    passed = [s for s in population if s.startswith("kept:tier")]
    kept = [*passed, "kept:disqualified"]
    dropped = [s for s in population
               if s.startswith("rejected:") and s != "rejected:obvious"]
    apart = [s for s in population if s.startswith("apart:")]
    tiers = ["kept:tier1", "kept:tier2", "kept:tier3"]
    notes = key["notes"]

    fit = tally(lambda m: m["verdict"] == "eligible")
    # Internships are kept on purpose but labeled apart: only permanent
    # jobs count as hits. Both readings are reported.
    fit_or_intern = tally(lambda m: m["verdict"] in ("eligible", "intern"))
    same = tally(lambda m: m["verdict"] == "same")
    alike = tally(lambda m: m["verdict"] in ("same", "same-role"))
    alert = tally(lambda m: m.get("reach") == "alert")
    useful = tally(lambda m: m.get("reach") in ("alert", "digest"))
    return {
        "split": split,
        "labeled": sum(map(len, marks.values())), "unsure": skipped,
        "filter": {
            "precision": fit.ratio(passed, passed, of_hits=False),
            "recall": fit.ratio(passed, kept + dropped, of_hits=True),
            "precision_with_internships": fit_or_intern.ratio(passed, passed, of_hits=False),
            "recall_with_internships": fit_or_intern.ratio(
                passed, kept + dropped, of_hits=True),
        },
        "dedupe": {
            "precision_same_opening": same.ratio(["merged"], ["merged"], of_hits=False),
            "precision_same_role": alike.ratio(["merged"], ["merged"], of_hits=False),
            "recall_upper_bound": same.ratio(
                ["merged"], ["merged", *apart], of_hits=True,
                sure=notes["merged_same_link"], sure_missed=notes["apart_same_link"],
            ),
        },
        "tiers": {
            "tier1_worth_an_alert": alert.ratio(["kept:tier1"], ["kept:tier1"], of_hits=False),
            "tier1_worth_seeing": useful.ratio(["kept:tier1"], ["kept:tier1"], of_hits=False),
            "tier2_worth_seeing": useful.ratio(["kept:tier2"], ["kept:tier2"], of_hits=False),
            "tier3_worth_seeing": useful.ratio(["kept:tier3"], ["kept:tier3"], of_hits=False),
            "alert_recall": alert.ratio(["kept:tier1"], tiers, of_hits=True),
        },
    }


def report(out: Path) -> None:
    key = json.loads((out / "key.json").read_text())
    labels = json.loads((out / "labels.json").read_text())
    results = {s: measure(key, labels, s) for s in ("all", "tune", "holdout")}
    _write(out / "results.json", results)
    whole = results["all"]
    print(f"{whole['labeled']} labels, {whole['unsure']} marked unsure and left out\n")
    for part in ("filter", "dedupe", "tiers"):
        for name, r in whole[part].items():
            line = "no labels yet" if r is None else (
                f"{r['value']:6.1%}   95% interval {r['low']:.1%} to {r['high']:.1%}"
                f"   n={r['labels']}")
            print(f"{part + '.' + name:34} {line}")
    wrong = Counter(
        (key["answers"][i]["stratum"], m["verdict"]) for i, m in labels.items()
        if i in key["answers"]
    )
    print("\nLabels by stratum")
    for (stratum, verdict), n in sorted(wrong.items()):
        print(f"  {stratum:45} {verdict:12} {n}")


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("snapshot", "draw", "report"))
    parser.add_argument("dir", type=Path)
    args = parser.parse_args(argv)
    if args.dir.resolve().is_relative_to(ROOT):
        parser.error("DIR is inside this public repo; labels are private, so use another folder")
    {"snapshot": snapshot, "draw": draw, "report": report}[args.step](args.dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
