"""Tests for Glorp's failure classification against a local adapter stub."""

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from glorp import audit, backend_unavailable, rejection, valid_checksums


STUB = """
import json
import os
import signal
import sys
import time

failure = sys.argv[1]
for line in sys.stdin:
    request = json.loads(line)
    op = request["op"]
    if '"op":"' not in line:
        print(json.dumps({"ok": False, "status": "unsupported", "error": "unknown op"}), flush=True)
        continue
    if op == "quit":
        break
    if failure == op:
        print(json.dumps({"ok": False, "error": f"{op} rejected"}), flush=True)
        continue
    if op == "call" and failure == "crash":
        os.kill(os.getpid(), signal.SIGKILL)
    if op == "call" and failure == "timeout":
        time.sleep(20)
    print(json.dumps({"ok": True, "module_id": "module", "instance_id": "instance",
                      "results": ["9" if failure == "wrong-result" else "7"]}), flush=True)
"""


class ClassificationTest(unittest.TestCase):
    def test_phase_distinctions(self):
        for phase, error, expected in (
            ("compile", "malformed section", "validation-failure"),
            ("compile", "compiler error", "compile-failure"),
            ("instantiate", "out of bounds memory access", "instantiation-failure"),
            ("call", "unreachable", "trap"),
            ("call", "RUNTIME ERROR", "runtime-error"),
            ("instantiate", "feature not supported", "unsupported"),
        ):
            with self.subTest(phase=phase, error=error):
                self.assertEqual(rejection(phase, {"error": error})[0], expected)

    def test_observed_protocol_statuses(self):
        item = {"wasm": "fixture.wasm", "export": "benchmark", "args": [], "expected": ["7"]}
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            for failure, expected, phase in (
                ("none", "pass", "call"),
                ("compile", "compile-failure", "compile"),
                ("instantiate", "instantiation-failure", "instantiate"),
                ("wrong-result", "wrong-result", "call"),
                ("crash", "crash", "call"),
                ("timeout", "timeout", "call"),
            ):
                with self.subTest(failure=failure):
                    result = asyncio.run(audit(cwd, [sys.executable, "-c", STUB, failure], cwd, item, 0.5))
                    self.assertEqual((result["status"], result["phase"]), (expected, phase))
                    if failure == "wrong-result":
                        self.assertEqual(result["observed"], [["9"], ["9"]])

    def test_checksum_mismatch_requires_two_actual_samples(self):
        self.assertTrue(valid_checksums("wrong-result", [["7"], ["9"]], ["7"]))
        self.assertFalse(valid_checksums("wrong-result", None, ["7"]))
        self.assertFalse(valid_checksums("wrong-result", [["7"], ["7"]], ["7"]))
        self.assertFalse(valid_checksums("pass", [["7"], ["9"]], ["7"]))

    def test_declared_but_unavailable_backends_are_explained(self):
        self.assertIn("x86-64", backend_unavailable({"target": "wamr-fast-jit", "platform": "linux/arm64"}))
        self.assertIn("Cranelift", backend_unavailable({"target": "wasmer-llvm", "platform": "linux/amd64"}))
        self.assertIsNone(backend_unavailable({"target": "wamr-fast-jit", "platform": "linux/amd64"}))


if __name__ == "__main__":
    unittest.main()
