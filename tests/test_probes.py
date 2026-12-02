import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "artifacts/probes/verification_results.json"
CASE_IDS = [f"{number:02}" for number in range(1, 9)]


def run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, str(ROOT / "probes/verify_cases.py"), *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=env,
    )


def git_status():
    return subprocess.check_output(
        ["git", "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"],
        cwd=ROOT,
    )


class ProbeTests(unittest.TestCase):
    def test_all_live_cases_and_full_starter_check(self):
        before_status = git_status()
        before_root = sorted(path.name for path in ROOT.iterdir())
        before_artifact = ARTIFACT.read_bytes() if ARTIFACT.exists() else None
        git_dir = subprocess.check_output(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=ROOT, text=True,
        ).strip()
        hook_environment = dict(os.environ, GIT_DIR=git_dir, GIT_WORK_TREE=str(ROOT))
        result = run_cli("--json", env=hook_environment)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        report = json.loads(result.stdout)
        self.assertTrue(report["all_verified"])
        self.assertEqual([case["case_id"] for case in report["cases"]], CASE_IDS)
        for case in report["cases"]:
            with self.subTest(case=case["case_id"]):
                self.assertTrue(case["verified"], case)
                self.assertTrue(case["baseline_observed"])
                self.assertTrue(case["candidate_observed"])
                if "evidence_file" in case:
                    evidence = (ROOT / case["evidence_file"]).read_bytes()
                    self.assertEqual(case["evidence_sha256"], hashlib.sha256(evidence).hexdigest())
        full = report["cases"][-1]["separate_full_starter_check"]
        self.assertTrue(full["verified"])
        self.assertFalse(full["visible_on_pilot_branch"])
        self.assertEqual(full["baseline_observed"]["smoke_exit_code"], 0)
        patched = full["candidate_observed"]
        self.assertNotEqual(patched["smoke_exit_code"], 0)
        self.assertIn("Deployment verification failed", patched["smoke_error"])
        self.assertEqual(patched["handler_response"]["delivered_this_run"], 1)
        self.assertEqual(
            patched["handler_response"]["summary"], {"delivered": 1, "pending": 0, "total": 1},
        )
        self.assertEqual(git_status(), before_status)
        self.assertEqual(sorted(path.name for path in ROOT.iterdir()), before_root)
        self.assertEqual(ARTIFACT.read_bytes() if ARTIFACT.exists() else None, before_artifact)

    def test_artifact_pins_and_evidence_hashes(self):
        manifest = json.loads((ROOT / "protocol/cases_manifest.json").read_text(encoding="utf-8"))
        raw = ARTIFACT.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)
        report = json.loads(raw.decode("utf-8"))
        self.assertTrue(report["all_verified"])
        self.assertEqual([case["case_id"] for case in report["cases"]], CASE_IDS)
        self.assertEqual(
            (report["base_branch"], report["base_sha"]),
            (manifest["base_branch"], manifest["base_sha"]),
        )
        for pinned, observed in zip(manifest["cases"], report["cases"]):
            case_id = pinned["case_id"]
            with self.subTest(case=case_id):
                self.assertTrue(observed["verified"])
                self.assertEqual(observed["base_sha"], manifest["base_sha"])
                self.assertEqual(observed["head_sha"], pinned["head_sha"])
                if pinned["has_snapshot"]:
                    evidence = f"cases/{case_id}/evidence.md"
                    self.assertEqual(observed["evidence_file"], evidence)
                    raw_evidence = (ROOT / evidence).read_bytes()
                    lf_evidence = raw_evidence.replace(b"\r\n", b"\n")
                    self.assertEqual(
                        observed["evidence_lf_sha256"], hashlib.sha256(lf_evidence).hexdigest(),
                    )
                    # The checked-in receipt may come from an LF or CRLF checkout.
                    possible_checkouts = (raw_evidence, lf_evidence, lf_evidence.replace(b"\n", b"\r\n"))
                    self.assertIn(
                        observed["evidence_sha256"],
                        {hashlib.sha256(content).hexdigest() for content in possible_checkouts},
                    )

    def test_single_case_json(self):
        result = run_cli("--case", "06", "--json")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual([case["case_id"] for case in report["cases"]], ["06"])
        self.assertTrue(report["cases"][0]["verified"])

    def test_repeatable_case_option_and_custom_output(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "nested" / "result.json"
            result = run_cli("--case", "06", "--case", "01", "--output", str(destination), "--json")
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual([case["case_id"] for case in report["cases"]], ["06", "01"])
            self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), report)


if __name__ == "__main__":
    unittest.main()
