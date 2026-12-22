"""Test Glorp snapshot reuse without executing workloads."""

from argparse import Namespace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import glorp
import glorp_history
import tracker


class SnapshotReuseTest(unittest.TestCase):
    def setUp(self):
        self.target = {
            "key": "wazero-compiler--linux-amd64", "target": "wazero-compiler", "runtime": "wazero",
            "platform": "linux/amd64", "runner": "ubuntu-24.04",
            "release": {"policy": "go-module", "version": "v1.12.0"},
        }
        self.plan = {
            "scope": "full", "source_revision": "a" * 40, "corpus_revision": "b" * 40,
            "corpus_manifest_sha256": "c" * 64, "selection_sha256": "d" * 64, "corpus_count": 1,
            "workloads": [{"id": "v1/check", "wasm_version": "1.0"}], "targets": [self.target],
        }
        with patch.object(glorp_history, "registry_build", return_value="recipe"):
            self.target["fingerprint"] = glorp_history.fingerprint(self.plan, self.target, Path("."))
        self.row = {
            **self.target, "status": "reported", "runtime_version": "v1.12.0",
            "tiers": {"1.0": {"wrong-result": 1, "not-run": 0}, "2.0": {"not-run": 0}, "3.0": {"not-run": 0}},
            "failure_phases": {"call": 1},
        }
        self.snapshot = {
            "schema": 1, "suite": "glorp", "source_revision": self.plan["source_revision"],
            "run_id": "100", "run_attempt": "1", "manifest_sha256": self.plan["corpus_manifest_sha256"],
            "corpus_count": 1, "selected_count": 1, "results": [self.row],
        }

    def select(self, verifier=lambda _: True):
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp)
            tracker.write(history / "latest.json", self.snapshot)
            return glorp_history.selections(self.plan, history, Path("."), verifier=verifier)

    def test_complete_result_including_a_mismatch_is_reused(self):
        result = self.select()[self.target["key"]][0]
        self.assertEqual(result["run_id"], "100")
        self.assertEqual(result["tiers"]["1.0"]["wrong-result"], 1)

    def test_reuse_requires_a_verified_matching_complete_snapshot(self):
        self.assertEqual(self.select(verifier=lambda _: False), {})
        for field, replacement in (
            ("fingerprint", "other-build"),
            ("status", "budget-exhausted"),
            ("runtime_version", "v1.11.0"),
            ("tiers", {"1.0": {"not-run": 1}}),
            ("tiers", {"1.0": {"harness-error": 1}}),
        ):
            with self.subTest(field=field), patch.dict(self.row, {field: replacement}):
                self.assertEqual(self.select(), {})
        with patch.dict(self.snapshot, {"manifest_sha256": "different"}):
            self.assertEqual(self.select(), {})

    def test_fingerprint_tracks_selected_workloads_release_and_platform(self):
        original = self.target["fingerprint"]
        with patch.object(glorp_history, "registry_build", return_value="recipe"):
            for field, value in (("platform", "linux/arm64"), ("release", {"version": "v1.13.0"})):
                with self.subTest(field=field), patch.dict(self.target, {field: value}):
                    self.assertNotEqual(original, glorp_history.fingerprint(self.plan, self.target, Path(".")))
            with patch.dict(self.plan, {"selection_sha256": "different-selection"}):
                self.assertNotEqual(original, glorp_history.fingerprint(self.plan, self.target, Path(".")))

    def test_host_provided_version_cannot_skip_the_adapter_probe(self):
        target = {**self.target, "release": {"policy": "system-safari"}}
        self.assertFalse(glorp_history.is_pinned(target))

    def test_collect_works_when_every_target_is_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.plan["reused_targets"] = {self.target["key"]: self.select()[self.target["key"]][0]}
            tracker.write(root / "plan.json", self.plan)
            glorp.collect(Namespace(plan=root / "plan.json", inputs=root / "missing", output=root / "report.json"))
            report = tracker.read(root / "report.json")
            self.assertEqual(report["status_counts"], {"reused": 1})
            self.assertEqual(report["results"][0]["reused_from"], {"run_id": "100", "run_attempt": "1"})
            self.assertEqual(report["results"][0]["tiers"], self.row["tiers"])


if __name__ == "__main__":
    unittest.main()
