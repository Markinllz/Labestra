"""Offline KT4 dataset audit and repeat accounting. No solver or model calls."""

import argparse
from collections import Counter
from datetime import datetime, timezone
from itertools import product
import json
from pathlib import Path

from labestra.data import load_cases, load_corpora, load_fragments, load_sources
from .acquire import sha256
from .freeze import PRIVATE_INPUTS
from .validation import (check, private_report, public_report, read_json, read_jsonl,
                         validate_gold_rows)

ROOT = Path(__file__).resolve().parents[1]
VARIANTS = ("baseline", "system")
REPEATS = (1, 2, 3)


def digest(path):
    return sha256(path.read_bytes())


def reviewed_public(root):
    """The original private dev/visible drafts predate the reviewed KT3 gold."""
    sources = {s.source_id: s for s in load_sources(root / "data/sources.jsonl")}
    fragments = {f.fragment_id: f for f in load_fragments(root / "data/fragments.jsonl")}
    corpora = {c.corpus_revision_id: c for c in load_corpora(root / "data/corpora.jsonl")}
    result = {}
    for split in ("dev", "visible"):
        path = root / f"eval/review/gold.{split}.jsonl"
        cases = load_cases(root / f"eval/{split}/tasks.jsonl")
        stats = validate_gold_rows(cases, read_jsonl(path), sources, fragments, corpora,
                                   require_reviewed=True)
        result[split] = {**stats, "sha256": digest(path)}
    return result


def audit(root, private=None):
    root = Path(root).resolve()
    public = public_report(root)
    manifest = root / "data/manifest.json"
    report = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "public_manifest_sha256": digest(manifest),
        "dataset_version": read_json(manifest)["dataset_version"],
        "public_inputs": public,
        "reviewed_public_gold": reviewed_public(root),
        "local_prompt_sha256": {p.name: digest(p) for p in sorted((root / "prompts").glob("*.txt"))},
        "private": None,
    }
    counts = {"visible": sum(public["cases"]["visible"].values())}
    check(counts["visible"] == 24, "expected 24 visible cases")
    if private is not None:
        directory = Path(private).absolute()
        for name in ("manifest.json", *PRIVATE_INPUTS):
            path = directory / name
            check(path.resolve() == directory.resolve() / name, "private file symlink")
        seal = directory / "manifest.json"
        fingerprint = digest(seal)
        stats = private_report(root, directory)
        check(digest(seal) == fingerprint, "private manifest changed during validation")
        counts["holdout"] = stats["holdout"]["cases"]
        check(counts["holdout"] == 12, "expected 12 holdout cases")
        report["private"] = {
            "manifest_sha256": fingerprint,
            "private_version": read_json(seal)["private_version"],
            "manifest_mtime_utc": datetime.fromtimestamp(seal.stat().st_mtime, timezone.utc).isoformat(),
            "sealed_at_utc": None,  # mtime is not an independent timestamp
            "sealed_gold": stats,
            "holdout_corpora": len(load_corpora(directory / "holdout/corpora.jsonl")),
        }
    report["planned_sessions"] = [
        {"split": split, "variant": variant, "repeat_index": repeat, "cases": count}
        for split, count in counts.items()
        for repeat, variant in product(REPEATS, VARIANTS)
    ]
    report["planned_runs"] = sum(s["cases"] for s in report["planned_sessions"])
    return report


def coverage(case_ids, observations):
    """Account for one live export per run, including failures. Never pick a winner."""
    expected = {(split, cid, variant, repeat)
                for split, ids in case_ids.items()
                for cid, variant, repeat in product(ids, VARIANTS, REPEATS)}
    attempts = Counter()
    runs, traces = set(), set()
    statuses = Counter()
    unknown = 0
    for row in observations:
        check(row["mode"] == "live", "exclude fixture/replay from the live export")
        key = (row["split"], row["case_id"], row["variant"], row["repeat_index"])
        check(type(row["repeat_index"]) is int and key in expected, "unexpected run")
        for field, seen in (("run_id", runs), ("trace_id", traces)):
            value = row[field]
            check(isinstance(value, str) and value.strip() and value not in seen,
                  f"missing or reused {field}")
            seen.add(value)
        check(row["status"] in ("completed", "needs_clarification", "cancelled", "failed",
                                "budget_exceeded"), "unknown run status")
        check(type(row["usage_complete"]) is bool, "missing usage flag")
        if row["usage_complete"]:
            for name in ("input_tokens", "output_tokens"):
                check(type(row[name]) is int and row[name] >= 0, "inconsistent usage")
        else:
            unknown += 1
        attempts[key] += 1
        statuses[row["status"]] += 1
    return {
        "expected": len(expected), "recorded": len(runs), "unique_slots": len(attempts),
        "missing": len(expected - attempts.keys()), "extra_attempts": len(runs) - len(attempts),
        "usage_unknown": unknown, "statuses": dict(statuses),
        "by_split": {
            split: {"expected": len(ids) * len(REPEATS) * len(VARIANTS),
                    "recorded": sum(n for key, n in attempts.items() if key[0] == split),
                    "unique_slots": sum(key[0] == split for key in attempts)}
            for split, ids in case_ids.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, help="explicit maintainer-only package")
    parser.add_argument("--live-export", type=Path, help="single experiment, one JSONL row per live run")
    args = parser.parse_args()
    try:
        report = audit(ROOT, args.private)
        if args.live_export:
            ids = {"visible": [c.case_id for c in load_cases(ROOT / "eval/visible/tasks.jsonl")]}
            if args.private:
                ids["holdout"] = [c.case_id for c in load_cases(args.private / "holdout/tasks.jsonl")]
            report["coverage"] = coverage(ids, read_jsonl(args.live_export))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.live_export:
            counts = report["coverage"]
            return int(any(counts[k] for k in ("missing", "extra_attempts", "usage_unknown")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Private parser errors may contain question text, IDs or labels.
        if args.private:
            parser.exit(2, "KT4 audit failed. Check package, manifests and export locally.\n")
        parser.exit(2, f"KT4 audit failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
