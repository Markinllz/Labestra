"""KT4 checks use public inputs and synthetic observations only."""

from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dataset_tools.kt4 import ROOT, audit, coverage


class KT4DatasetTests(unittest.TestCase):
    def test_public_only_by_default(self):
        with patch("dataset_tools.kt4.private_report", side_effect=AssertionError):
            report = audit(ROOT)
        self.assertIsNone(report["private"])
        self.assertEqual(report["planned_runs"], 144)
        self.assertEqual(report["reviewed_public_gold"]["visible"]["reviewed"], 24)
        self.assertEqual(report["reviewed_public_gold"]["dev"]["reviewed"], 6)
        self.assertEqual({s["split"] for s in report["planned_sessions"]}, {"visible"})

    def test_manifest_statistics_and_no_private_content(self):
        with tempfile.TemporaryDirectory() as name:
            private = Path(name)
            (private / "manifest.json").write_text('{"private_version":"test"}')
            stats = {"holdout": {"cases": 12, "reviewed": 0}}
            (private / "holdout").mkdir()
            (private / "holdout/corpora.jsonl").write_text(
                '{"collection_id":"test","corpus_revision_id":"hidden-id","source_ids":[]}')
            with patch("dataset_tools.kt4.private_report", return_value=stats):
                report = audit(ROOT, private)
                self.assertEqual(report["planned_runs"], 216)
                self.assertEqual(len(report["planned_sessions"]), 12)
                self.assertIsNone(report["private"]["sealed_at_utc"])
                self.assertNotIn(name, json.dumps(report))
                self.assertNotIn("hidden-id", json.dumps(report))
                stats["holdout"]["cases"] = 11
                with self.assertRaisesRegex(ValueError, "12 holdout"):
                    audit(ROOT, private)

    def test_symlink_rejected_before_validation(self):
        with tempfile.TemporaryDirectory() as name:
            private = Path(name)
            (private / "manifest.json").symlink_to(ROOT / "data/manifest.json")
            with self.assertRaisesRegex(ValueError, "symlink"):
                audit(ROOT, private)


class KT4CoverageTests(unittest.TestCase):
    def setUp(self):
        self.cases = {"visible": ["v"], "holdout": ["h"]}
        self.rows = []
        for (split, ids), variant, repeat in product(self.cases.items(), ("baseline", "system"), (1, 2, 3)):
            n = len(self.rows)
            self.rows.append(dict(split=split, case_id=ids[0], variant=variant, repeat_index=repeat,
                                  run_id=f"r-{n}", trace_id=f"t-{n}", mode="live", status="completed",
                                  usage_complete=True, input_tokens=0, output_tokens=0))

    def test_failures_and_unknown_usage_retained(self):
        self.rows[-1].update(status="failed", usage_complete=False, input_tokens=None, output_tokens=None)
        report = coverage(self.cases, self.rows)
        self.assertEqual(report["statuses"], {"completed": 11, "failed": 1})
        self.assertEqual(report["usage_unknown"], 1)
        self.assertEqual(report["missing"], 0)
        self.assertNotIn("case_id", json.dumps(report))

    def test_duplicate_cannot_compensate_for_missing_repeat(self):
        self.rows[-1] = dict(self.rows[0], run_id="retry", trace_id="new")
        report = coverage(self.cases, self.rows)
        self.assertEqual((report["expected"], report["recorded"]), (12, 12))
        self.assertEqual((report["missing"], report["extra_attempts"]), (1, 1))

    def test_invalid_observations(self):
        for field, value in (("run_id", "r-0"), ("trace_id", "t-0"), ("trace_id", " "),
                             ("mode", "fixture"), ("mode", "replay"), ("split", "dev"),
                             ("repeat_index", True), ("repeat_index", 4), ("input_tokens", None),
                             ("usage_complete", "false"), ("case_id", "v"), ("status", "unknown")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                coverage(self.cases, self.rows[:-1] + [dict(self.rows[-1], **{field: value})])
