"""Focused regression tests for build.py diagnostic report metadata and logd handling."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build  # noqa: E402

SAMPLE_RESULTS = [
    ("backend", True, 1.23456, "compiled ok", "target/debug/app"),
    ("frontend", False, 0.5, "missing npm", None),
]


class DiagnosticReportMetadataTests(unittest.TestCase):
    def test_success_report_includes_commit_modules_and_logd_path(self):
        report = build.build_diagnostic_report(
            SAMPLE_RESULTS,
            "abc12345",
            logd_relpaths=["diagnostic/build-abc12345.logd"],
            password="test-password",
        )

        self.assertEqual(report["commit"], "abc12345")
        self.assertEqual(report["diagnostic_logd"], "diagnostic/build-abc12345.logd")
        self.assertIsNone(report["diagnostic_logd_error"])
        self.assertFalse(report["chunked"])
        self.assertIsNone(report["chunk_size_bytes"])
        self.assertEqual(report["password"], "test-password")
        self.assertEqual(report["total_modules"], 2)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(
            report["decrypt_command"],
            "encryptly unpack diagnostic/build-abc12345.logd <outdir> --password test-password",
        )
        self.assertIn("diagnostic/build-abc12345.logd", report["pr_note"])

        modules = {module["name"]: module for module in report["modules"]}
        self.assertEqual(modules["backend"]["status"], "PASS")
        self.assertEqual(modules["backend"]["elapsed_seconds"], 1.235)
        self.assertEqual(modules["backend"]["artifact"], "target/debug/app")
        self.assertEqual(modules["backend"]["output"], "compiled ok")
        self.assertEqual(modules["frontend"]["status"], "FAIL")
        self.assertIsNone(modules["frontend"]["artifact"])
        self.assertIsInstance(report["generated_at"], str)

    def test_failure_report_has_error_and_no_valid_logd_reference(self):
        report = build.build_diagnostic_report(
            SAMPLE_RESULTS,
            "abc12345",
            logd_error="encryptly pack failed",
        )

        self.assertEqual(report["commit"], "abc12345")
        self.assertIsNone(report["diagnostic_logd"])
        self.assertEqual(report["diagnostic_logd_error"], "encryptly pack failed")
        self.assertIsNone(report["decrypt_command"])
        self.assertIn("was not created", report["pr_note"])
        self.assertEqual(report["total_modules"], 2)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 1)

    def test_chunked_report_lists_all_parts_and_reassembly_target(self):
        parts = [
            "diagnostic/build-abc12345-part001.logd",
            "diagnostic/build-abc12345-part002.logd",
        ]
        report = build.build_diagnostic_report(
            SAMPLE_RESULTS,
            "abc12345",
            logd_relpaths=parts,
            password="hidden",
            chunked=True,
        )

        self.assertEqual(report["diagnostic_logd"], parts)
        self.assertIsNone(report["diagnostic_logd_error"])
        self.assertTrue(report["chunked"])
        self.assertEqual(report["chunk_size_bytes"], build.DIAGNOSTIC_CHUNK_SIZE)
        self.assertEqual(
            report["decrypt_command"],
            f"encryptly unpack {Path('diagnostic') / 'build-abc12345.logd'} <outdir> --password hidden",
        )
        for part in parts:
            self.assertIn(part, report["pr_note"])


class SplitDiagnosticLogdTests(unittest.TestCase):
    def test_small_file_is_kept_as_single_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            logd = Path(tmp) / "build-abc12345.logd"
            logd.write_bytes(b"small")

            result = build.split_diagnostic_logd(logd, chunk_size=32)

            self.assertEqual(result, [logd])
            self.assertTrue(logd.exists())

    def test_large_file_is_split_and_original_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            logd = Path(tmp) / "build-abc12345.logd"
            payload = b"0123456789abcdefghij"  # 20 bytes
            logd.write_bytes(payload)

            parts = build.split_diagnostic_logd(logd, chunk_size=8)

            self.assertEqual(
                [part.name for part in parts],
                [
                    "build-abc12345-part001.logd",
                    "build-abc12345-part002.logd",
                    "build-abc12345-part003.logd",
                ],
            )
            self.assertFalse(logd.exists())
            self.assertEqual(b"".join(part.read_bytes() for part in parts), payload)


class GenerateLogdTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.diagnostic_dir = self.tmp / "diagnostic"
        self.patches = [
            mock.patch.object(build, "ROOT", self.tmp),
            mock.patch.object(build, "DIAGNOSTIC_DIR", self.diagnostic_dir),
            mock.patch.object(build, "current_commit_id", return_value="abc12345"),
            mock.patch.object(build, "collect_system_info", return_value="system snapshot"),
            mock.patch.object(build.Path, "home", return_value=self.tmp),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        self.metadata_path = self.diagnostic_dir / "build-abc12345.json"

    def _read_report(self) -> dict:
        return json.loads(self.metadata_path.read_text(encoding="utf-8"))

    def test_successful_generation_writes_report_and_claims_logd(self):
        fake_encryptly = self.tmp / "encryptly"

        def fake_run(cmd, **kwargs):
            logd_path = Path(cmd[2])
            self.assertEqual(Path(cmd[0]), fake_encryptly)
            self.assertEqual(cmd[1], "pack")
            self.assertIn("--include", cmd)
            logd_path.write_bytes(b"encrypted diagnostic bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef\n", stderr="")

        with mock.patch.object(build, "get_encryptly_bin", return_value=fake_encryptly), \
                mock.patch.object(build, "subprocess") as mock_subprocess, \
                contextlib.redirect_stdout(io.StringIO()):
            mock_subprocess.run.side_effect = fake_run
            ok = build.generate_logd(SAMPLE_RESULTS)

        self.assertTrue(ok)
        logd_path = self.diagnostic_dir / "build-abc12345.logd"
        self.assertTrue(logd_path.exists())
        self.assertGreater(logd_path.stat().st_size, 0)
        report = self._read_report()
        expected_relpath = str(Path("diagnostic") / "build-abc12345.logd")
        self.assertEqual(report["commit"], "abc12345")
        self.assertEqual(report["diagnostic_logd"], expected_relpath)
        self.assertIsNone(report["diagnostic_logd_error"])
        self.assertEqual(report["password"], "deadbeef")
        self.assertEqual(
            report["decrypt_command"],
            f"encryptly unpack {expected_relpath} <outdir> --password deadbeef",
        )
        self.assertEqual(report["total_modules"], 2)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 1)

    def test_failed_generation_records_error_without_claiming_archive(self):
        def fake_run(cmd, **kwargs):
            # Simulate a partial file left behind by a failed pack attempt.
            Path(cmd[2]).write_bytes(b"partial")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pack failed")

        with mock.patch.object(build, "get_encryptly_bin", return_value=self.tmp / "encryptly"), \
                mock.patch.object(build, "subprocess") as mock_subprocess, \
                contextlib.redirect_stdout(io.StringIO()):
            mock_subprocess.run.side_effect = fake_run
            ok = build.generate_logd(SAMPLE_RESULTS)

        self.assertFalse(ok)
        self.assertFalse((self.diagnostic_dir / "build-abc12345.logd").exists())
        report = self._read_report()
        self.assertEqual(report["commit"], "abc12345")
        self.assertIsNone(report["diagnostic_logd"])
        self.assertEqual(report["diagnostic_logd_error"], "pack failed")
        self.assertIsNone(report["decrypt_command"])
        self.assertIn("was not created", report["pr_note"])

    def test_chunked_generation_reports_part_paths_and_base_decrypt_target(self):
        fake_encryptly = self.tmp / "encryptly"
        real_split = build.split_diagnostic_logd

        def split_small(logd_path):
            return real_split(logd_path, chunk_size=8)

        def fake_run(cmd, **kwargs):
            Path(cmd[2]).write_bytes(b"0123456789abcdefghij")
            return subprocess.CompletedProcess(cmd, 0, stdout="cafebabe\n", stderr="")

        with mock.patch.object(build, "get_encryptly_bin", return_value=fake_encryptly), \
                mock.patch.object(build, "split_diagnostic_logd", side_effect=split_small), \
                mock.patch.object(build, "subprocess") as mock_subprocess, \
                contextlib.redirect_stdout(io.StringIO()):
            mock_subprocess.run.side_effect = fake_run
            ok = build.generate_logd(SAMPLE_RESULTS)

        self.assertTrue(ok)
        self.assertFalse((self.diagnostic_dir / "build-abc12345.logd").exists())
        parts = sorted(self.diagnostic_dir.glob("build-abc12345-part*.logd"))
        self.assertEqual(len(parts), 3)
        report = self._read_report()
        self.assertTrue(report["chunked"])
        self.assertEqual(
            report["diagnostic_logd"],
            [
                str(Path("diagnostic") / f"build-abc12345-part{index:03d}.logd")
                for index in range(1, 4)
            ],
        )
        self.assertIsNone(report["diagnostic_logd_error"])
        target = str(Path("diagnostic") / "build-abc12345.logd")
        self.assertEqual(
            report["decrypt_command"],
            f"encryptly unpack {target} <outdir> --password cafebabe",
        )


if __name__ == "__main__":
    unittest.main()
