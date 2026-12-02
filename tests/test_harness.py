import hashlib
import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from harness.capture import classify
from harness.cli import build_parser
from harness.config import Config, hash_body
from harness.github_client import GitHubClient
from harness.grade import blind_export, unblind_grades
from harness.ledger import Ledger
from harness.report import render_report
from harness.runner import Runner


ROOT = Path(__file__).resolve().parents[1]
ORDER = ["01", "04", "07", "02", "05", "08", "03", "06"]


class FakeClock:
    def __init__(self):
        self.now = 1800000000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeGit:
    def __init__(self):
        self.refs = {}

    def push_base(self, repo, source, sha):
        self.refs[(repo, "main")] = sha

    def push_head(self, repo, source, sha, branch):
        current = self.refs.setdefault((repo, branch), sha)
        if current != sha:
            raise RuntimeError("branch points at a different commit")


class FakeGitHub:
    def __init__(self, git, base_sha):
        self.git = git
        self.base_sha = base_sha
        self.prs = {}
        self.requests = []
        self.render = lambda _repo, _number, _surface: []
        self.comments = {}
        self.overrides = {}

    @staticmethod
    def response(data, status=200, headers=None):
        return status, headers or {}, json.dumps(data).encode("utf-8")

    def __call__(self, method, url, _headers, body):
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        path = parsed.path.split("/")[2:]
        repo, tail = "/".join(path[:2]), path[2:]
        self.requests.append((method, repo, tail, query))
        override = self.overrides.get((method, parsed.path))
        if override:
            return override.pop(0)
        if not tail:
            return self.response({"private": True, "full_name": repo})
        if tail == ["pulls"] and method == "GET":
            owner, branch = query["head"][0].split(":", 1)
            assert repo.split("/", 1)[0] == owner and query["state"] == ["all"] and query["base"] == ["main"]
            return self.response([row for (target, _), row in self.prs.items()
                                  if target == repo and row["head"]["ref"] == branch])
        if tail == ["pulls"] and method == "POST":
            payload = json.loads(body)
            number = 1 + sum(target == repo for target, _ in self.prs)
            pr = {
                "number": number, "html_url": f"https://github.com/{repo}/pull/{number}",
                "base": {"sha": self.git.refs.get((repo, "main"), self.base_sha), "ref": "main"},
                "head": {"sha": self.git.refs[(repo, payload["head"])], "ref": payload["head"]},
                "body": payload["body"].replace("\n", "\r\n"), "title": payload["title"],
            }
            self.prs[(repo, number)] = pr
            return self.response(pr, 201)
        if tail[0] == "commits":
            if tail[-1] == "check-runs":
                items = self.render(repo, tail[1], "check_runs")
                return self.response({"total_count": len(items), "check_runs": items})
            if tail[-1] == "statuses":
                return self.response(self.render(repo, tail[1], "statuses"))
        number = int(tail[1])
        if tail[0] == "issues":
            comments = self.comments.setdefault((repo, number), [])
            if method == "POST":
                comment = {"id": 100, "body": json.loads(body)["body"], "user": {"login": "operator"}}
                comments.append(comment)
                return self.response(comment, 201)
            return self.response(comments + self.render(repo, number, "issue_comments"))
        surface = "reviews" if tail[-1] == "reviews" else "inline_comments"
        return self.response(self.render(repo, number, surface))


def bot_item(text, item_id=17, login="proofline[bot]"):
    return {"id": item_id, "user": {"login": login, "type": "Bot"}, "body": text,
            "html_url": "https://github.com/fixture/bench-proofline-code-only/pull/1#discussion_r17"}


CODERABBIT = "coderabbitai[bot]"
PROOFLINE_PROGRESS = (
    "<!-- proofline:deep-review-announcement -->\r\n"
    "Proofline is running a Deep Review of [`420baea`](https://example.invalid/commit) "
    "because it changes a database migration. It takes longer than a usual review, "
    "and Proofline posts its findings once, when it ends."
)
CODERABBIT_PROGRESS = (
    "<!-- coderabbit-ai-generated:v1 -->\n"
    "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
    "<!-- This is an auto-generated comment: review in progress by coderabbit.ai -->\n"
    "<details><summary>Review info</summary>Plan: Advanced</details>\n"
    "<!-- end of auto-generated comment: review in progress by coderabbit.ai -->"
)
CODERABBIT_WALKTHROUGH = (
    "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
    "## Walkthrough\nChanges: order reports by scheduled time.\n"
    "## Merge Risk\nLow.\n## Finishing Touches\nOptional follow-up."
)
CODERABBIT_BODY_SUFFIX = (
    "\n\n<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
    "## Summary by CodeRabbit\n\nChanges the ordering of report history.\n"
    "<!-- end of auto-generated comment: summarize by coderabbit.ai -->"
)


def coderabbit_review(actionable):
    return {**bot_item(f"**Actionable comments posted: {actionable}**\n\nReview info\nPlan: Advanced",
                       login=CODERABBIT), "state": "COMMENTED"}


def coderabbit_check(status="completed"):
    return {
        "id": 16, "name": "CodeRabbit", "status": status,
        "conclusion": "success" if status == "completed" else None,
    }


class SimulatedCrash(BaseException):
    pass


class HarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_config = Config(ROOT)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = deepcopy(self.source_config)
        for provider in self.config.providers.values():
            provider["repos"] = {key: value.replace("<OWNER>", "fixture")
                                 for key, value in provider["repos"].items()}
        self.clock = FakeClock()
        self.git = FakeGit()
        self.api = FakeGitHub(self.git, self.config.manifest["base_sha"])
        self.github = GitHubClient(transport=self.api, token="fake", sleep=self.clock.sleep, clock=self.clock.time)
        self.ledger = Ledger(":memory:")
        self.addCleanup(lambda: self.ledger.close())
        self.runner = Runner(self.config, self.ledger, self.git, self.github, output_root=self.root,
                             clock=self.clock.time, sleep=self.clock.sleep)
        self.attempts = self.runner.plan()
        self.repo = self.config.providers["proofline"]["repos"]["code_only"]

    def row(self, case_id="01", condition="code_only", run_id=1, provider="proofline"):
        return self.ledger.get((provider, case_id, condition, run_id))

    def test_plan_interleaves_and_pins_37_attempts(self):
        primaries = [row for row in self.attempts if not row["is_repeat"]]
        self.assertEqual(len(self.attempts), 37)
        self.assertEqual(sum(row["condition"] == "code_only" for row in primaries), 24)
        self.assertEqual(sum(row["condition"] == "with_snapshot" for row in primaries), 9)
        self.assertEqual([row["case_id"] for row in primaries
                          if row["provider_id"] == "proofline" and row["condition"] == "code_only"], ORDER)
        first = self.row()
        self.assertEqual(first["head_sha"], self.config.cases["01"]["head_sha"])
        self.assertEqual(first["base_sha"], self.config.manifest["base_sha"])
        self.assertEqual(len(first["rubric_commit_sha"]), 40)
        self.assertEqual(first["pr_body_sha256"], hash_body(self.config.pr_content("01", "code_only")[1]))
        self.assertEqual(self.runner.plan(), self.attempts)

    def test_snapshot_exact_body_and_isolation(self):
        _, body, evidence_hash = self.config.pr_content("04", "with_snapshot")
        original = (ROOT / "cases/04/body.md").read_text(encoding="utf-8")
        evidence = (ROOT / "cases/04/evidence.md").read_text(encoding="utf-8")
        self.assertEqual(body, original + "\n\n---\n\n## Deployment context snapshot\n\n" + evidence)
        self.assertEqual(evidence_hash, hashlib.sha256(evidence.encode("utf-8")).hexdigest())
        self.assertEqual(hash_body(body), self.row("04", "with_snapshot")["pr_body_sha256"])
        with self.assertRaisesRegex(ValueError, "code.only"):
            self.runner.run("proofline", "with_snapshot", ["04"])
        repos = self.config.providers["proofline"]["repos"]
        original_repo = repos["with_snapshot"]
        repos["with_snapshot"] = repos["code_only"]
        with self.assertRaises(ValueError):
            self.runner.run("proofline", "with_snapshot", ["04"], allow_partial_code_only=True)
        self.assertFalse(self.api.prs)
        repos["with_snapshot"] = original_repo
        self.api.render = lambda _r, _n, surface: [bot_item("No issues found")] if surface == "issue_comments" else []
        self.runner.run("proofline", "with_snapshot", ["04"], allow_partial_code_only=True)
        self.assertEqual(self.row("04", "with_snapshot")["status"], "completed")

    def test_forced_crash_adopts_existing_pr_preserves_deadline_and_capture(self):
        def crash(_pr):
            raise ValueError("Process interrupted after PR creation")

        self.ledger.close()
        database = self.root / "ledger.sqlite"
        self.ledger = self.runner.ledger = Ledger(database)
        self.runner.plan()
        self.runner.after_pr_create_hook = crash
        self.api.render = lambda _r, _n, surface: [bot_item("The cursor drops tied rows.")] if surface == "inline_comments" else []
        with self.assertRaisesRegex(ValueError, "Process interrupted"):
            self.runner.run("proofline", "code_only", ["01"])
        pending = self.row()
        self.assertEqual(len(self.api.prs), 1)
        self.assertIsNone(pending["pr_number"])
        self.ledger.close()
        self.ledger = self.runner.ledger = Ledger(database)
        self.clock.sleep(30)
        self.runner.after_pr_create_hook = None
        self.runner.resume("proofline", "code_only")
        actual = self.row()
        self.assertEqual((actual["status"], actual["pr_number"]), ("completed", 1))
        self.assertEqual(actual["deadline_at"], pending["deadline_at"])
        capture = self.root / actual["artifact_path"]
        first = capture.read_bytes(), capture.stat().st_mtime_ns
        self.runner.resume("proofline", "code_only")
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual((capture.read_bytes(), capture.stat().st_mtime_ns), first)

    def test_edited_existing_pr_is_never_adopted(self):
        def crash(_pr):
            raise SimulatedCrash

        self.runner.after_pr_create_hook = crash
        with self.assertRaises(SimulatedCrash):
            self.runner.run("proofline", "code_only", ["01"])
        self.api.prs[(self.repo, 1)]["body"] = "Edited body"
        self.runner.after_pr_create_hook = None
        self.runner.resume("proofline", "code_only")
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual(self.row()["status"], "error")
        self.assertIsNone(self.row()["pr_number"])
        self.assertIn("body", self.row()["last_error"].lower())

    def test_late_resume_recovers_pr_without_collecting_past_deadline(self):
        def crash(_pr):
            raise SimulatedCrash

        self.runner.after_pr_create_hook = crash
        with self.assertRaises(SimulatedCrash):
            self.runner.run("proofline", "code_only", ["01"])
        deadline = self.row()["deadline_at"]
        self.clock.sleep(self.config.review_window_seconds + 1)
        self.runner.after_pr_create_hook = None
        self.runner.resume("proofline", "code_only")
        row = self.row()
        self.assertEqual((row["status"], row["deadline_at"], row["pr_number"], row["poll_count"]),
                         ("timeout", deadline, 1, 0))
        self.assertEqual(len(self.api.prs), 1)

    def test_summary_timeout_zero_findings_and_provider_quota(self):
        provider = self.config.providers["proofline"]
        self.assertIsNone(classify(provider, {"issue_comments": [bot_item("Walkthrough: review in progress")]})[0])
        self.assertIsNone(classify(provider, {})[0])
        self.assertEqual(classify(provider, {"issue_comments": [bot_item("No issues found")]})[0], "completed")
        self.api.render = lambda _r, _n, surface: [bot_item("Walkthrough: review in progress")] if surface == "issue_comments" else []
        self.runner.run("proofline", "code_only", ["01"], poll_interval=200)
        self.assertEqual(self.row()["status"], "timeout")
        self.api.render = lambda _r, _n, surface: [bot_item("Review quota exceeded")] if surface == "issue_comments" else []
        self.runner.run("proofline", "code_only", ["04", "07"])
        self.assertEqual(self.row("04")["status"], "quota_stop")
        self.assertEqual(self.row("07")["status"], "unattempted")
        self.api.render = lambda _r, _n, surface: [bot_item("No findings")] if surface == "reviews" else []
        self.runner.run("proofline", "with_snapshot", ["04"], allow_partial_code_only=True)
        snapshot = self.row("04", "with_snapshot")
        self.assertEqual(snapshot["status"], "completed")
        raw = json.loads((self.root / snapshot["artifact_path"]).read_bytes())
        self.assertEqual(hash_body(raw["metadata"]["pr_body"]), snapshot["pr_body_sha256"])

    def test_repeat_branches_share_sha_and_flag_check_ambiguity(self):
        self.config.providers["proofline"]["output_surfaces"].append("check_runs")
        check = {"id": 4, "name": "Proofline", "status": "completed", "conclusion": "success",
                 "app": {"slug": "proofline"}, "output": {"summary": "No issues found"}}
        def render(_repo, _number, surface):
            return {"check_runs": [check], "issue_comments": [bot_item("No issues found")]}.get(surface, [])

        self.api.render = render
        self.runner.run("proofline", "code_only", ["01"], include_repeats=True)
        primary, repeat = self.row(), self.row(run_id=2)
        self.assertEqual([row["status"] for row in (primary, repeat)], ["completed", "completed"])
        self.assertEqual(primary["head_sha"], repeat["head_sha"])
        self.assertEqual([row["head_branch"] for row in (primary, repeat)], ["bench/code-only/01/r1", "bench/code-only/01/r2"])
        self.assertEqual(repeat["check_attribution_ambiguous"], 1)
        self.assertEqual(len(self.api.prs), 2)

    def test_poll_skips_unconfigured_checks_for_realistic_provider_reviews(self):
        allowed = ["reviews", "inline_comments", "issue_comments", "statuses"]
        fixtures = {
            "proofline": (
                "prooflinedev[bot]", "reviews",
                "<!-- proofline:review-publication:case-01 -->",
                ["The timestamp-only cursor skips rows tied at the page boundary."],
            ),
            "greptile": (
                "greptile-apps[bot]", "issue_comments",
                "<!-- greptile_summary -->\n## PR Summary\nOrder the history by scheduled time.",
                ["The next page excludes reports with the same scheduled time.",
                 "Include the report ID in the cursor to continue within a timestamp."],
            ),
        }
        for provider_id, (login, summary_surface, summary, findings) in fixtures.items():
            with self.subTest(provider=provider_id):
                provider = self.config.providers[provider_id]
                provider["output_surfaces"] = allowed.copy()
                repo = provider["repos"]["code_only"]
                head = self.row(provider=provider_id)["head_sha"]
                self.api.overrides[("GET", f"/repos/{repo}/commits/{head}/check-runs")] = [
                    self.api.response({"message": "Resource not accessible by personal access token"}, 403)
                ]
                marker = bot_item(summary, item_id=16, login=login)
                if summary_surface == "reviews":
                    marker["state"] = "COMMENTED"
                inline = [bot_item(body, item_id=number, login=login)
                          for number, body in enumerate(findings, start=17)]
                responses = {summary_surface: [marker], "inline_comments": inline}
                self.api.render = lambda _repo, _number, surface: responses.get(surface, [])

                self.runner.run(provider_id, "code_only", ["01"])

                row = self.row(provider=provider_id)
                self.assertEqual((row["status"], row["terminal_signal_kind"]), ("completed", "inline_comment"))
                self.assertFalse(any(route[-1:] == ["check-runs"] for _, _, route, _ in self.api.requests))
                captured = json.loads((self.root / row["artifact_path"]).read_bytes())["surfaces"]
                self.assertEqual(set(captured), {*allowed, "check_runs"})
                self.assertEqual(captured["check_runs"], [])
                self.assertEqual(captured[summary_surface], [marker])
                self.assertEqual(captured["inline_comments"], inline)

    def test_github_capture_defaults_to_all_surfaces(self):
        captures = self.github.capture(self.repo, 1, self.row()["head_sha"])
        self.assertEqual(set(captures), {"reviews", "inline_comments", "issue_comments", "check_runs", "statuses"})
        self.assertEqual(len(self.api.requests), 5)
        self.assertTrue(any(route[-1:] == ["check-runs"] for _, _, route, _ in self.api.requests))

    def test_coderabbit_waits_for_review_and_its_published_inline_comment(self):
        started = self.clock.time()
        stage_two = {
            "reviews": [coderabbit_review(1)],
            "inline_comments": [bot_item("Pagination drops tied rows.", login=CODERABBIT)],
            "check_runs": [coderabbit_check()],
            "issue_comments": [bot_item(CODERABBIT_WALKTHROUGH, login=CODERABBIT)],
        }

        def render(_repo, _number, surface):
            elapsed = self.clock.time() - started
            if elapsed < 15:
                return [bot_item(CODERABBIT_PROGRESS, login=CODERABBIT)] if surface == "issue_comments" else []
            if elapsed < 30 and surface == "inline_comments":
                return []
            return stage_two.get(surface, [])

        self.api.render = render
        self.runner.run("coderabbit", "code_only", ["01"])
        row = self.row(provider="coderabbit")
        self.assertEqual((row["status"], row["poll_count"]), ("completed", 3))
        raw = json.loads((self.root / row["artifact_path"]).read_bytes())
        for surface, items in stage_two.items():
            self.assertEqual(raw["surfaces"][surface], items)

    def test_coderabbit_zero_findings_requires_review_or_completed_check(self):
        provider = self.config.providers["coderabbit"]
        for issue_body in (CODERABBIT_PROGRESS, CODERABBIT_WALKTHROUGH, "Looks good."):
            surfaces = {"issue_comments": [bot_item(issue_body, login=CODERABBIT)]}
            self.assertEqual(classify(provider, surfaces), (None, None))
        self.assertEqual(classify(provider, {**surfaces, "check_runs": [coderabbit_check("in_progress")]}),
                         (None, None))
        self.assertEqual(classify(provider, {**surfaces, "reviews": [coderabbit_review(0)]}),
                         ("completed", "explicit_no_findings"))
        self.assertEqual(classify(provider, {**surfaces, "check_runs": [coderabbit_check()]}),
                         ("completed", "completed_check_run"))

    def test_coderabbit_adoption_allows_one_summary_suffix_but_rejects_manual_edits(self):
        row = self.row(provider="coderabbit")
        title, body, _ = self.config.pr_content("01", "code_only")
        pr = {
            "base": {"sha": row["base_sha"]}, "head": {"sha": row["head_sha"]},
            "title": title, "number": 1, "html_url": "https://github.com/fixture/coderabbit/pull/1",
        }
        augmented = body.rstrip("\n") + CODERABBIT_BODY_SUFFIX
        self.runner._validate_pr(row, {**pr, "body": augmented.replace("\n", "\r\n")}, title)
        self.runner._validate_pr(row, {**pr, "body": augmented.replace("summarize", "release notes")}, title)
        for changed in (
            body.rstrip("\n") + " manually edited" + CODERABBIT_BODY_SUFFIX,
            augmented + "\n\nManually appended text.",
            augmented + CODERABBIT_BODY_SUFFIX,
            augmented.replace("<!-- end of", "<!-- unclosed", 1),
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "body"):
                self.runner._validate_pr(row, {**pr, "body": changed}, title)
        with self.assertRaisesRegex(ValueError, "body"):
            self.runner._validate_pr(self.row(), {**pr, "body": augmented}, title)

    def test_coderabbit_recapture_reads_existing_pr_and_preserves_early_receipt(self):
        provider_id = "coderabbit"
        repo = self.config.providers[provider_id]["repos"]["code_only"]
        self.api.render = lambda _repo, _number, surface: (
            [bot_item(CODERABBIT_PROGRESS, login=CODERABBIT)] if surface == "issue_comments" else []
        )
        with patch("harness.runner.classify", return_value=("completed", "substantive_issue_comment")):
            self.runner.run(provider_id, "code_only", ["01"])
        original = self.row(provider=provider_id)
        old = self.root / original["artifact_path"]
        original_bytes = old.read_bytes()
        pr = self.api.prs[(repo, 1)]
        pr["body"] = pr["body"].rstrip("\r\n") + CODERABBIT_BODY_SUFFIX
        self.clock.sleep(700)
        self.api.requests.clear()

        with self.assertRaisesRegex(ValueError, "terminal"):
            self.runner.recapture(provider_id, "code_only", "01", 1, 1)
        self.assertEqual(self.row(provider=provider_id), original)

        pr["body"] += "\n\nA manual edit."
        with self.assertRaisesRegex(ValueError, "body"):
            self.runner.recapture(provider_id, "code_only", "01", 1, 1)
        pr["body"] = pr["body"].removesuffix("\n\nA manual edit.")
        with self.assertRaisesRegex(ValueError, "PR number"):
            self.runner.recapture(provider_id, "code_only", "01", 1, 2)

        stage_two = {
            "reviews": [coderabbit_review(1)],
            "inline_comments": [bot_item("Found a pagination bug.", login=CODERABBIT)],
            "check_runs": [coderabbit_check()],
            "issue_comments": [bot_item(CODERABBIT_WALKTHROUGH, login=CODERABBIT)],
        }
        self.api.render = lambda _repo, _number, surface: stage_two.get(surface, [])
        with patch.object(self.ledger, "update", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.runner.recapture(provider_id, "code_only", "01", 1, 1)
        self.assertEqual(self.row(provider=provider_id), original)
        requests = len(self.api.requests)
        repaired = self.runner.recapture(provider_id, "code_only", "01", 1, 1)
        self.assertEqual(len(self.api.requests), requests)
        receipt = self.root / repaired["artifact_path"]
        capture = json.loads(receipt.read_bytes())
        self.assertEqual(len(self.api.prs), 1)
        self.assertTrue(all(method == "GET" for method, *_ in self.api.requests))
        self.assertEqual(old.read_bytes(), original_bytes)
        self.assertNotEqual(receipt, old)
        self.assertEqual(capture["metadata"]["receipt_kind"], "retrospective_recapture")
        self.assertEqual(capture["metadata"]["archived_artifact_path"], original["artifact_path"])
        self.assertEqual(repaired["pr_number"], 1)
        self.assertEqual(repaired["deadline_at"], original["deadline_at"])
        self.assertEqual([len(capture["surfaces"][name]) for name in stage_two], [1, 1, 1, 1])
        exported = json.loads((self.root / "artifacts/runs/attempts.json").read_bytes())
        self.assertIn(repaired, exported["attempts"])
        self.assertEqual(exported["events"][-1]["event_type"], "recaptured")
        requests = len(self.api.requests)
        self.assertEqual(self.runner.recapture(provider_id, "code_only", "01", 1, 1), repaired)
        self.assertEqual(len(self.api.requests), requests)

    def test_proofline_deep_review_announcement_keeps_polling(self):
        provider = self.config.providers["proofline"]
        notice = bot_item(PROOFLINE_PROGRESS, login="prooflinedev[bot]")
        self.assertEqual(classify(provider, {"issue_comments": [notice]}), (None, None))
        started = self.clock.time()

        def render(_repo, _number, surface):
            if surface == "issue_comments":
                return [notice]
            if surface == "inline_comments" and self.clock.time() > started:
                return [bot_item("Older workers still query the dropped column.", item_id=18, login="prooflinedev[bot]")]
            return []

        self.api.render = render
        self.runner.run("proofline", "code_only", ["04"])
        row = self.row("04")
        self.assertEqual((row["status"], row["terminal_signal_kind"], row["poll_count"]),
                         ("completed", "inline_comment", 2))

    def test_recapture_reads_existing_proofline_and_greptile_reviews(self):
        fixtures = (
            ("proofline", "code_only", "04", "prooflinedev[bot]", PROOFLINE_PROGRESS, 3, 0),
            ("greptile", "with_snapshot", "05", "greptile-apps[bot]",
             "<!-- greptile_summary -->\nReview summary with findings.", 1, 1),
        )
        for provider_id, condition, case_id, login, issue_text, inline_count, ambiguous in fixtures:
            with self.subTest(provider=provider_id):
                args = build_parser().parse_args([
                    "recapture", "--provider", provider_id, "--condition", condition,
                    "--case", case_id, "--run-id", "1", "--pr", "1",
                ])
                notice = bot_item(issue_text, login=login)
                self.api.render = lambda _repo, _number, surface: [notice] if surface == "issue_comments" else []
                with patch("harness.runner.classify", return_value=("completed", "substantive_issue_comment")):
                    self.runner.run(provider_id, condition, [case_id], allow_partial_code_only=True)
                original = self.row(case_id, condition, provider=provider_id)
                old_path = self.root / original["artifact_path"]
                old_bytes = old_path.read_bytes()
                self.clock.sleep(700)
                self.api.requests.clear()
                pr_count = len(self.api.prs)

                def recapture():
                    return self.runner.recapture(args.provider, args.condition, args.case, args.run_id, args.pr)

                with self.assertRaisesRegex(ValueError, "terminal"):
                    recapture()
                self.assertEqual(self.row(case_id, condition, provider=provider_id), original)

                stage_two = {
                    "reviews": [{**bot_item("Review submitted.", login=login), "state": "COMMENTED"}],
                    "inline_comments": [bot_item(f"Finding {n}.", item_id=n, login=login)
                                        for n in range(1, inline_count + 1)],
                    "issue_comments": [notice],
                    "check_runs": [{"id": 1, "name": self.config.providers[provider_id]["display_name"],
                                    "status": "completed", "conclusion": "success", "pull_requests": [{"number": 1}]}],
                }
                self.api.render = lambda _repo, _number, surface: stage_two.get(surface, [])
                self.assertEqual(classify(self.config.providers[provider_id], stage_two),
                                 ("completed", "inline_comment"))
                updated = recapture()
                capture = json.loads((self.root / updated["artifact_path"]).read_bytes())
                self.assertEqual(updated["artifact_path"], old_path.relative_to(self.root).with_suffix(".recapture.json").as_posix())
                self.assertEqual(updated["pr_number"], 1)
                self.assertEqual(updated["terminal_signal_kind"], "inline_comment")
                self.assertEqual(updated["deadline_at"], original["deadline_at"])
                self.assertEqual(updated["check_attribution_ambiguous"], ambiguous)
                self.assertEqual(capture["metadata"]["check_attribution_ambiguous"], ambiguous)
                self.assertEqual(capture["metadata"]["archived_artifact_sha256"], hashlib.sha256(old_bytes).hexdigest())
                self.assertEqual(capture["surfaces"], {**stage_two, "statuses": []})
                self.assertEqual(old_path.read_bytes(), old_bytes)
                self.assertEqual(len(self.api.prs), pr_count)
                self.assertTrue(self.api.requests)
                self.assertTrue(all(method == "GET" for method, *_ in self.api.requests))
                exported = json.loads((self.root / "artifacts/runs/attempts.json").read_bytes())
                self.assertIn(updated, exported["attempts"])
                self.assertEqual(exported["events"][-1]["event_type"], "recaptured")

    def test_crash_after_capture_publication_recovers_receipt(self):
        self.api.render = lambda _r, _n, surface: [bot_item("No issues found")] if surface == "reviews" else []
        update = self.ledger.update

        def crash_on_completion(*args, **kwargs):
            if kwargs.get("status") == "completed":
                raise SimulatedCrash
            return update(*args, **kwargs)

        with patch.object(self.ledger, "update", crash_on_completion), self.assertRaises(SimulatedCrash):
            self.runner.run("proofline", "code_only", ["01"])
        self.assertEqual(self.row()["status"], "polling")
        capture = self.root / "artifacts/raw_reviews/proofline/code_only/01/r1.json"
        original = capture.read_bytes(), capture.stat().st_mtime_ns
        remote_calls = len(self.api.requests)
        self.runner.resume("proofline", "code_only")
        self.assertEqual(self.row()["status"], "completed")
        self.assertEqual(len(self.api.requests), remote_calls)
        self.assertEqual((capture.read_bytes(), capture.stat().st_mtime_ns), original)

    def test_crash_before_capture_publication_finalizes_saved_observation(self):
        self.api.render = lambda _r, _n, surface: [bot_item("No issues found")] if surface == "reviews" else []
        with patch("harness.runner.write_capture", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.runner.run("proofline", "code_only", ["01"])
        pending = self.row()
        self.assertEqual(pending["status"], "polling")
        self.clock.sleep(self.config.review_window_seconds + 1)
        remote_calls = len(self.api.requests)
        self.runner.resume("proofline", "code_only")
        self.assertEqual(self.row()["status"], "completed")
        self.assertEqual(self.row()["deadline_at"], pending["deadline_at"])
        self.assertEqual(len(self.api.requests), remote_calls)

    def test_timeout_reset_archives_receipt_and_reuses_the_pr(self):
        self.runner.run("proofline", "code_only", ["01"], poll_interval=300)
        timed_out = self.row()
        self.assertEqual(timed_out["status"], "timeout")
        receipt = self.root / timed_out["artifact_path"]
        before = receipt.read_bytes()
        self.api.render = lambda _r, _n, surface: [bot_item("No findings")] if surface == "reviews" else []
        self.runner.resume("proofline", "code_only", reset_timeout=True)
        finished = self.row()
        self.assertEqual((finished["status"], finished["pr_number"]), ("completed", timed_out["pr_number"]))
        self.assertEqual(finished["started_at"], timed_out["started_at"])
        self.assertNotEqual(finished["deadline_at"], timed_out["deadline_at"])
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual([item.read_bytes() for item in receipt.parent.glob("r1.timeout-*.json")], [before])

    def test_http_retry_and_pagination(self):
        path = f"/repos/{self.repo}/pulls"
        branch = self.row()["head_branch"]
        self.api.overrides[("GET", path)] = [
            self.api.response({"message": "Please retry later"}, 503, {"Retry-After": "1"}),
            self.api.response([], headers={"Link": f'<https://api.github.com{path}?page=2>; rel="next"'}),
            self.api.response([{"number": 21}]),
        ]
        retries = []
        self.github.on_retry = retries.append
        self.assertEqual(self.github.find_pr(self.repo, branch, "main"), {"number": 21})
        self.assertEqual([event["status"] for event in retries], [503])
        self.assertEqual(len(self.api.requests), 3)
        self.api.overrides[("POST", path)] = [self.api.response({}, 503, {"Retry-After": "1"})]
        self.api.render = lambda _r, _n, surface: [bot_item("No findings")] if surface == "reviews" else []
        self.runner.run("proofline", "code_only", ["01"])
        methods = [method for method, _repo, tail, _query in self.api.requests[3:] if tail == ["pulls"]]
        self.assertEqual(methods, ["GET", "POST", "GET", "POST"])
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual(self.row()["retry_count"], 1)

    def test_blind_export_removes_run_ids_and_check_timing(self):
        run_id = "3bd1046b-c9d5-403d-ba7c-37fb6f120052"
        inline_id = "9DF1781A-617B-4ADC-9840-F781D280FC89"
        check = coderabbit_check()
        check["output"] = {"summary": (
            f"Result: Success\n**Run ID:** `{run_id}`\n"
            "Started at: 2026-11-29T15:50:55Z\n"
            "- **Duration**: 167s\n\n"
            "| Step | Status | Time |\n| --- | --- | --- |\n"
            "| Prepare repository workspace | Completed | 394ms |\n"
            "| Time taken | | 167s |\n\n"
            "| Finding | Time |\n| --- | --- |\n| Tied rows | After the first page |"
        )}

        def findings(_repo, _number, surface):
            if surface == "check_runs":
                return [check]
            if surface == "inline_comments":
                return [bot_item(f"The cursor drops tied rows. Reference `{inline_id}`.\n"
                                 "Duration: tied rows never load.", login=CODERABBIT)]
            return []

        self.api.render = findings
        self.runner.run("coderabbit", "code_only", ["01"])
        output = self.root / "artifacts/grading/blind_packet.json"
        packet = blind_export(self.root, self.ledger.attempts(), self.config.providers, output)
        self.assertEqual(len(packet["items"]), 1)
        sources = {source["surface"]: source["text"] for source in packet["items"][0]["sources"]}
        self.assertIn("The cursor drops tied rows.", sources["inline_comments"])
        self.assertIn("Duration: tied rows never load.", sources["inline_comments"])
        self.assertIn("| Tied rows | After the first page |", sources["check_runs"])
        self.assertNotIn("Duration", sources["check_runs"])
        for path in (output, self.root / "artifacts/grades/grades_template.json"):
            text = path.read_text(encoding="utf-8")
            for identifier in (run_id, inline_id, "Run ID", "Started at", "2026-11-29T15:50:55Z",
                               "167s", "| Step | Status | Time |", "Prepare repository workspace", "394ms"):
                with self.subTest(path=path.name, identifier=identifier):
                    self.assertNotIn(identifier, text)

    def test_blind_export_and_end_to_end_report(self):
        identifying = f"Proofline proofline[bot] {self.repo} https://github.com/{self.repo}/pull/1"

        def findings(repo, _number, surface):
            if surface != "inline_comments":
                return []
            login = "greptile-apps[bot]" if "greptile" in repo else "proofline[bot]"
            return [bot_item(f"Pagination skips ties. {identifying}", login=login)]

        self.api.render = findings
        self.runner.run("proofline", "code_only", ["01"], include_repeats=True)
        self.runner.run("greptile", "code_only", ["01"])
        self.runner.run("proofline", "with_snapshot", ["04"], allow_partial_code_only=True)
        self.api.render = lambda _r, _n, surface: [bot_item("Review quota exceeded")] if surface == "issue_comments" else []
        self.runner.run("proofline", "code_only", ["04"])
        self.api.render = lambda _r, _n, _surface: []
        self.runner.run("greptile", "code_only", ["04"], poll_interval=300)
        attempts = self.ledger.attempts()

        packet_file = self.root / "artifacts/grading/blind_packet.json"
        packet = blind_export(self.root, attempts, self.config.providers, packet_file)
        self.assertEqual(len(packet["items"]), 4)
        text = packet_file.read_text(encoding="utf-8").casefold()
        for token in ("proofline", "proofline[bot]", "greptile", "coderabbit", self.repo, "github.com"):
            self.assertNotIn(token.casefold(), text)
        mapping = json.loads((self.root / ".bench/blind_map.json").read_bytes())
        self.assertEqual(set(mapping), {item["item_id"] for item in packet["items"]})
        self.assertEqual({row["provider_id"] for row in mapping.values()}, {"proofline", "greptile"})

        template = self.root / "artifacts/grades/grades_template.json"
        grades = json.loads(template.read_bytes())
        for item in grades["items"]:
            item["layer_3_expected_finding_recall"] = "hit"
            if item["condition"] == "with_snapshot":
                item["snapshot_consumed"] = "yes"
                item["site_attribution"] = "exact"
            for claim in item["layer_2_claims"]:
                claim.update(verdict="supported", mechanism_accurate=True, scope_accurate=True,
                             missing_deployment_fact_named=False, is_valid_extra=False, note="Verified")
        grades_file = self.root / "artifacts/grades/grades.json"
        unblinded_file = self.root / "artifacts/grades/graded_unblinded.json"
        grades_file.write_bytes(json.dumps(grades).encode("utf-8"))
        unblinded = unblind_grades(self.root, attempts, grades_file, unblinded_file)
        for item in unblinded["items"]:
            source = item["layer_2_claims"][0]["sources"][0]
            self.assertEqual(source["id"], "inline_comments:17")
            self.assertTrue(source["url"].endswith("#discussion_r17"))
            self.assertEqual(item["head_sha"], next(
                row["head_sha"] for row in attempts if row["artifact_path"] == item["artifact_path"]
            ))

        for relative in ("protocol/rubric.yaml", "protocol/cases_manifest.json",
                         "artifacts/probes/verification_results.json"):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, path)
        report = render_report(self.root, attempts, unblinded_file)
        self.assertIn(f"[{self.row()['head_sha']}](../protocol/cases_manifest.json)", report)
        for section in ("Denominators", "Operational coverage matrix", "Shared completed-case detection",
                        "Deployment-context shift", "Repeatability agreement", "Replayable evidence index"):
            self.assertIn(f"## {section}", report)
        for measure, count in (("Distinct providers", 3), ("Distinct cases", 8), ("Planned attempts", 37),
                               ("Completed primary pairs", 3), ("Repeat runs", 4), ("Completed repeat runs", 1)):
            self.assertIn(f"| {measure} | {count} |", report)
        for evidence in ("quota_stop", "timeout", "unattempted", "greptile + proofline", "| 01 |",
                         "python probes/verify_cases.py --case 01", "raw_reviews/proofline/code_only/01/r1.json",
                         "rubric.yaml#L", "#discussion_r17", self.row()["head_sha"]):
            self.assertTrue(evidence in report, evidence)

        unblinded["items"][0]["layer_2_claims"][0]["sources"][0]["url"] = "https://github.com/other/wrong/pull/99"
        unblinded_file.write_bytes(json.dumps(unblinded).encode("utf-8"))
        with self.assertRaisesRegex(ValueError, "source ID or URL"):
            render_report(self.root, attempts, unblinded_file)


if __name__ == "__main__":
    unittest.main()
