"""Run and resume pinned attempts without recreating pull requests."""

import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .capture import classify, matching_checks, write_capture
from .config import hash_body
from .github_client import SURFACES, GitHubDeadlineError, GitHubError
from .ledger import TERMINAL, attempt_key


ATTEMPTS_PATH = Path("artifacts/runs/attempts.json")
CHECK_ATTRIBUTION_NOTE = "Commit-scoped check runs may also belong to another PR sharing this head SHA."
ACTIVE = {"unattempted", "branch_pushed", "pr_opened", "polling"}
CAPTURE_PINS = (
    "provider_id", "case_id", "condition", "run_id", "repo_full_name", "base_sha",
    "head_sha", "pr_body_sha256", "rubric_commit_sha", "rubric_sha256", "started_at", "deadline_at",
)
CODERABBIT_SUMMARY_START = re.compile(
    r"<!-- This is an auto-generated comment: (summarize|release notes) by coderabbit\.ai -->\n"
)
CODERABBIT_SUMMARY_HEADING = re.compile(r"(?im)^(?:#{1,6}[ \t]+|\*\*)Summary by CodeRabbit\b")


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def epoch(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


class _AfterCreateError(Exception):
    """Distinguish a simulated crash from an operational failure."""


class Runner:
    def __init__(self, config, ledger, git=None, github=None, *, output_root=None, attempts_path=None,
                 clock=time.time, sleep=time.sleep, after_pr_create_hook=None):
        self.config = config
        self.ledger = ledger
        self.git = git
        self.github = github
        self.root = Path(output_root) if output_root is not None else config.root
        self.attempts_path = Path(attempts_path) if attempts_path is not None else self.root / ATTEMPTS_PATH
        self.clock = clock
        self.sleep = sleep
        self.after_pr_create_hook = after_pr_create_hook

    def now(self):
        return utc(self.clock())

    def plan(self, provider_ids=None):
        attempts = self.ledger.seed(
            self.config.planned_rows(provider_ids), self.config.manifest["execution_order"], self.now(),
        )
        self.ledger.export(self.attempts_path)
        return attempts

    def init_sandboxes(self, provider_id, condition="all", dry_run=False):
        provider = self.config.providers[provider_id]
        conditions = self.config.manifest["conditions"] if condition == "all" else [condition]
        result = []
        for entry in conditions:
            repo = provider["repos"][entry] if dry_run else self.config.validate_live_repo(provider_id, entry)
            result.append({"repo": repo, "condition": entry, "branch": "main", "sha": self.config.manifest["base_sha"]})
        if not dry_run:
            for target in result:
                self._verify_private(target["repo"])
            for target in result:
                self.git.push_base(target["repo"], self.config.base_source_branch, target["sha"])
        return result

    def run(self, provider_id, condition, case_ids=None, *, include_repeats=False, poll_interval=15,
            stop_on_quota=True, allow_partial_code_only=False):
        rows = self._select(provider_id, condition)
        if case_ids is not None:
            missing = set(case_ids) - {row["case_id"] for row in rows}
            if missing:
                raise ValueError(f"Cases are unavailable for {condition}: {', '.join(sorted(missing))}")
            rows = [row for row in rows if row["case_id"] in case_ids]
        rows = [row for row in rows if include_repeats or not row["is_repeat"]]
        return self._batch(rows, poll_interval, stop_on_quota, allow_partial_code_only)

    def resume(self, provider_id=None, condition=None, *, reset_timeout=False, poll_interval=15,
               stop_on_quota=True, allow_partial_code_only=False):
        rows = [
            row for row in self._select(provider_id, condition, required=False)
            if (row["status"] in ACTIVE and row["started_at"] is not None)
            or (reset_timeout and row["status"] == "timeout")
        ]
        return self._batch(rows, poll_interval, stop_on_quota, allow_partial_code_only, reset_timeout)

    def recapture(self, provider_id, condition, case_id, run_id, pr_number):
        """Take a retrospective, GET-only receipt for a known early capture."""
        repo = self.config.validate_live_repo(provider_id, condition)
        key = (provider_id, case_id, condition, run_id)
        row = self.ledger.get(key)
        if (row["status"] != "completed" or row["pr_number"] != pr_number
                or repo.casefold() != row["repo_full_name"].casefold()):
            raise ValueError("Recapture requires the recorded, completed attempt and its exact PR number.")
        self._assert_completed_capture(row)
        original = self._capture_path(row)
        replacement = original.with_name(f"{original.stem}.recapture.json")
        if row["artifact_path"] == replacement.as_posix():
            self.ledger.export(self.attempts_path)
            return row
        if row["artifact_path"] != original.as_posix() or row["terminal_signal_kind"] != "substantive_issue_comment":
            raise ValueError("Recapture requires the original premature issue-comment receipt.")

        provider = self.config.providers[provider_id]
        title, body, evidence = self.config.pr_content(case_id, condition)
        if hash_body(body) != row["pr_body_sha256"] or evidence != row["evidence_sha256"]:
            raise ValueError("The current case inputs differ from the pinned attempt.")
        archived_sha = hashlib.sha256((self.root / original).read_bytes()).hexdigest()
        archive = {
            "receipt_kind": "retrospective_recapture",
            "archived_artifact_path": original.as_posix(),
            "archived_artifact_sha256": archived_sha,
            "original_completed_at": row["completed_at"],
        }
        destination = self.root / replacement
        if not destination.is_file():
            deadline = self.clock() + self.config.review_window_seconds
            self._verify_private(repo, deadline=deadline)
            pr = self.github.find_pr(repo, row["head_branch"], row["base_branch"], deadline=deadline)
            if pr is None:
                raise ValueError("The recorded PR was not found. Recapture can only read an existing PR.")
            self._validate_pr(row, pr, title)
            observed = self.github.capture(
                repo, pr_number, row["head_sha"], deadline=deadline,
                surfaces=provider.get("output_surfaces", SURFACES),
            )
            status, signal = self._signal(row, provider, observed)
            if status != "completed" or signal == "substantive_issue_comment":
                raise ValueError("No terminal review beyond the issue-comment signal is visible. The early receipt is still active.")
            ambiguous = bool(matching_checks(provider, observed)) and self._shared_head(row)
            at = self.now()
            metadata = {
                **row, **archive, "artifact_path": replacement.as_posix(), "terminal_signal_kind": signal,
                "pr_title": title, "pr_body": body, "completed_at": at, "last_observed_at": at,
                "check_attribution_ambiguous": int(ambiguous),
                "attribution_note": CHECK_ATTRIBUTION_NOTE if ambiguous else None,
            }
            try:
                write_capture(destination, {"metadata": metadata, "surfaces": observed})
            except FileExistsError:
                pass  # A concurrent or interrupted recapture may have published it.

        capture = json.loads(destination.read_bytes())
        metadata = capture["metadata"]
        observed = capture["surfaces"]
        status, signal = self._signal(row, provider, observed)
        ambiguous = int(bool(matching_checks(provider, observed)) and self._shared_head(row))
        if (any(metadata.get(pin) != row[pin] for pin in (*CAPTURE_PINS, "pr_number", "pr_url"))
                or any(metadata.get(field) != value for field, value in archive.items())
                or metadata.get("artifact_path") != replacement.as_posix()
                or status != "completed" or signal == "substantive_issue_comment"
                or metadata.get("terminal_signal_kind") != signal
                or metadata.get("check_attribution_ambiguous") != ambiguous):
            raise ValueError("Existing recapture does not match the pinned attempt and early receipt.")
        repaired = self.ledger.update(
            key, self.now(), "recaptured", expected={"completed"}, expected_artifact_path=original.as_posix(),
            detail={**archive, "original_terminal_signal_kind": row["terminal_signal_kind"],
                    "artifact_path": replacement.as_posix()},
            artifact_path=replacement.as_posix(), terminal_signal_kind=signal,
            completed_at=metadata["completed_at"], check_attribution_ambiguous=ambiguous,
        )
        self.ledger.export(self.attempts_path)
        return repaired

    def _select(self, provider_id, condition, required=True):
        if provider_id is not None and provider_id not in self.config.providers:
            raise ValueError(f"Unknown provider: {provider_id}")
        rows = [
            row for row in self.ledger.attempts()
            if (provider_id is None or row["provider_id"] == provider_id)
            and (condition is None or row["condition"] == condition)
        ]
        if required and not rows:
            raise ValueError("No matching attempts are planned. Run plan first.")
        return rows

    def _batch(self, rows, poll_interval, stop_on_quota, allow_partial_code_only, reset_timeout=False):
        if not 0 < poll_interval <= 3600:
            raise ValueError("Poll interval must be greater than zero and at most 3600 seconds")
        previous_stops = {}
        if stop_on_quota:
            for row in self.ledger.attempts():
                if row["status"] == "quota_stop":
                    previous_stops.setdefault(row["provider_id"], set()).add(row["condition"])
        blocked = set()
        result = []
        try:
            for row in rows:
                if row["status"] in TERMINAL and not (reset_timeout and row["status"] == "timeout"):
                    if row["status"] == "completed":
                        self._assert_completed_capture(row)
                    continue
                provider_id = row["provider_id"]
                stops = previous_stops.get(provider_id)
                explicit_snapshot_override = (
                    allow_partial_code_only and row["condition"] == "with_snapshot" and stops == {"code_only"}
                )
                if row["started_at"] is None and (provider_id in blocked or (stops and not explicit_snapshot_override)):
                    continue
                self._check_isolation(row, allow_partial_code_only)
                if row["status"] == "timeout":
                    row = self._reset_timeout(row)
                updated = self._execute(row, poll_interval)
                result.append(updated)
                if stop_on_quota and updated["status"] == "quota_stop":
                    blocked.add(row["provider_id"])
        finally:
            self.ledger.export(self.attempts_path)
        return result

    def _check_isolation(self, row, allow_partial):
        repo = self.config.validate_live_repo(row["provider_id"], row["condition"])
        if repo.casefold() != row["repo_full_name"].casefold():
            raise ValueError("The sandbox differs from the planned repository. Run plan after configuring placeholders.")
        if row["condition"] == "with_snapshot" and not allow_partial:
            primary = [item for item in self._select(row["provider_id"], "code_only") if not item["is_repeat"]]
            if not primary or any(item["status"] not in TERMINAL for item in primary):
                raise ValueError("Finish the provider's primary code_only attempts or use --allow-partial-code-only.")

    def _verify_private(self, repo, **options):
        info = self.github.get_repo(repo, **options)
        if (info.get("private") is not True or info.get("visibility", "private") != "private"
                or info.get("full_name", "").casefold() != repo.casefold()):
            raise ValueError(f"Expected a private sandbox at {repo}")

    def _capture_path(self, row):
        return Path("artifacts/raw_reviews") / row["provider_id"] / row["condition"] / row["case_id"] / f"r{row['run_id']}.json"

    def _assert_completed_capture(self, row):
        if row["artifact_path"] is None or not (self.root / row["artifact_path"]).is_file():
            raise ValueError(f"Completed attempt is missing its immutable capture: {attempt_key(row)}")

    def _reset_timeout(self, row):
        archived = None
        if row["artifact_path"]:
            source = self.root / row["artifact_path"]
            if source.is_file():
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                archived = source.with_name(f"{source.stem}.timeout-{digest}{source.suffix}")
                if archived.exists() and archived.read_bytes() != source.read_bytes():
                    raise ValueError(f"Timeout archive conflict: {archived}")
                # This preserves the old receipt before the attempt is reopened.
                source.replace(archived)
            else:
                # Recover the archive link if interrupted after the rename.
                for candidate in sorted(source.parent.glob(f"{source.stem}.timeout-*{source.suffix}")):
                    metadata = json.loads(candidate.read_bytes())["metadata"]
                    if metadata.get("status") == "timeout" and all(
                        metadata.get(field) == row[field] for field in CAPTURE_PINS
                    ):
                        archived = candidate
                        break
        now = self.clock()
        reopened = self.ledger.update(
            attempt_key(row), utc(now), "timeout_reset", expected={"timeout"}, status="branch_pushed",
            deadline_at=utc(now + self.config.review_window_seconds), completed_at=None, artifact_path=None,
            terminal_signal_kind=None, check_attribution_ambiguous=0, last_error=None,
            detail={"previous_deadline_at": row["deadline_at"],
                    "archived_artifact_path": archived.relative_to(self.root).as_posix() if archived else None},
        )
        if reopened["status"] == "branch_pushed":
            self.ledger.checkpoint(attempt_key(row), {})
        return reopened

    def _validate_pr(self, row, pr, title):
        if pr.get("base", {}).get("sha") != row["base_sha"] or pr.get("head", {}).get("sha") != row["head_sha"]:
            raise ValueError("Existing pull request differs from the pinned base or head SHA")
        actual_body = pr.get("body") or ""
        if (hash_body(actual_body) != row["pr_body_sha256"]
                and not self._matches_coderabbit_summary(row, actual_body)):
            raise ValueError("Existing pull request body does not match the pinned body hash")
        if pr.get("title") != title:
            raise ValueError("Existing pull request title does not match the case title")
        if not isinstance(pr.get("number"), int) or not pr.get("html_url"):
            raise ValueError("GitHub response is missing the pull request number or URL")
        if row["pr_number"] is not None and row["pr_number"] != pr["number"]:
            raise ValueError("Existing pull request number differs from the ledger")

    def _matches_coderabbit_summary(self, row, actual_body):
        if row["provider_id"] != "coderabbit":
            return False
        _, pinned_body, _ = self.config.pr_content(row["case_id"], row["condition"])
        if hash_body(pinned_body) != row["pr_body_sha256"]:
            return False
        body = actual_body.replace("\r\n", "\n")
        prefix = pinned_body.rstrip("\n") + "\n"
        if not body.startswith(prefix):
            return False
        suffix = body[len(prefix):].lstrip("\n")
        start = CODERABBIT_SUMMARY_START.match(suffix)
        if not start:
            return False
        end_marker = f"<!-- end of auto-generated comment: {start[1]} by coderabbit.ai -->"
        content, end, trailing = suffix[start.end():].partition(end_marker)
        return bool(
            content.endswith("\n") and end and not trailing.strip()
            and not CODERABBIT_SUMMARY_START.search(content) and CODERABBIT_SUMMARY_HEADING.search(content)
        )

    def _ensure_pr(self, row, title, body, deadline):
        repo, head, base = (row[field] for field in ("repo_full_name", "head_branch", "base_branch"))
        def lookup():
            return self.github.find_pr(repo, head, base, deadline=deadline)

        def create():
            if row["pr_number"] is not None:
                raise ValueError("Previously recorded pull request could not be found by its pinned branches")
            return self.github.create_pr(repo, title, body, head, base, deadline=deadline)

        existing, created = self._post_with_lookup(lookup, create, deadline, "create_pr", repeat_safe=True)
        if created and self.after_pr_create_hook is not None:
            try:
                self.after_pr_create_hook(existing)
            except Exception as error:
                raise _AfterCreateError from error
        return self._adopt_pr(row, existing, title)

    def _post_with_lookup(self, lookup, post, deadline, action, *, repeat_safe=False):
        for attempt in range(3):
            existing = lookup()
            if existing is not None:
                return existing, False
            try:
                return post(), True
            except GitHubDeadlineError:
                raise
            except GitHubError as error:
                # After a failed POST, an authoritative read may show it
                # succeeded. A PR is unique by open head/base pair, but
                # comments have no such protection.
                if error.retry_after is None and error.status not in {None, 201, 409, 422}:
                    raise
                delay = error.retry_after
                retry = attempt < 2 and delay is not None and (repeat_safe or error.status in {403, 429})
                if not retry:
                    existing = lookup()
                    if existing is not None:
                        return existing, False
                    raise
                delay = max(delay, 2**attempt)
                if self.clock() + delay >= deadline:
                    existing = lookup()
                    if existing is not None:
                        return existing, False
                    raise GitHubDeadlineError("GitHub retry would exceed the review deadline")
                if self.github.on_retry is not None:
                    self.github.on_retry({"method": "POST", "action": action, "attempt": attempt + 1,
                                          "status": error.status, "delay_seconds": delay})
                self.sleep(delay)

    def _adopt_pr(self, row, existing, title):
        self._validate_pr(row, existing, title)
        return self.ledger.update(
            attempt_key(row), self.now(), "pr_opened", expected={"branch_pushed"}, status="pr_opened",
            pr_number=existing["number"], pr_url=existing["html_url"],
        )

    def _trigger(self, row, provider, deadline):
        if provider["trigger_mode"] != "comment_command":
            return
        repo, number, command = row["repo_full_name"], row["pr_number"], provider["trigger_comment"]

        def lookup():
            comments = self.github.list_issue_comments(repo, number, deadline=deadline)
            return next((item for item in comments if item.get("body") == command), None)

        self._post_with_lookup(lookup, lambda: self.github.post_comment(repo, number, command, deadline=deadline),
                               deadline, "trigger_review")

    def _execute(self, row, poll_interval):
        key = attempt_key(row)
        if row["status"] == "completed":
            self._assert_completed_capture(row)
            return row
        provider = self.config.providers[row["provider_id"]]
        title, body, evidence_hash = self.config.pr_content(row["case_id"], row["condition"])
        if hash_body(body) != row["pr_body_sha256"] or evidence_hash != row["evidence_sha256"]:
            raise ValueError("The current case inputs differ from the pinned attempt")
        now = self.clock()
        row = self.ledger.start(key, utc(now), utc(now + self.config.review_window_seconds))
        path = self._capture_path(row)
        if (self.root / path).is_file():
            return self._adopt_capture(row, path)
        deadline = epoch(row["deadline_at"])
        previous_retry = self.github.on_retry

        def record_retry(detail):
            self.ledger.count(key, self.now(), "retry_count", "api_retry", detail)
            if previous_retry is not None:
                previous_retry(detail)

        self.github.on_retry = record_retry
        try:
            previous, observed_at = self.ledger.last_poll(key)
            if previous and row["status"] == "polling":
                status, kind = self._signal(row, provider, previous)
                if status:
                    return self._finish(row, provider, path, status, kind, previous, observed_at=observed_at)
            if self.clock() >= deadline:
                if row["status"] == "branch_pushed" and row["pr_number"] is None:
                    # Reconcile a possibly accepted POST without opening a new
                    # PR or treating out-of-window observations as a review.
                    existing = self.github.find_pr(row["repo_full_name"], row["head_branch"], row["base_branch"],
                                                   deadline=self.clock() + 15)
                    if existing is not None:
                        row = self._adopt_pr(row, existing, title)
                raise GitHubDeadlineError("Review deadline elapsed before polling")
            self._verify_private(row["repo_full_name"], deadline=deadline)
            if row["status"] in {"unattempted", "branch_pushed"}:
                self.git.push_head(
                    row["repo_full_name"], self.config.case_source_branch(row["case_id"]),
                    row["head_sha"], row["head_branch"],
                )
                row = self.ledger.update(
                    key, self.now(), "branch_pushed", expected={"unattempted"}, status="branch_pushed",
                )
                if row["status"] == "branch_pushed":
                    row = self._ensure_pr(row, title, body, deadline)
            elif row["status"] in {"pr_opened", "polling"}:
                # A resumed attempt may have been edited while the process was down.
                self._ensure_pr(row, title, body, deadline)
            if row["status"] == "pr_opened":
                self._trigger(row, provider, deadline)
                row = self.ledger.update(key, self.now(), "polling", expected={"pr_opened"}, status="polling")
            if row["status"] in TERMINAL:
                return row
            return self._poll(row, provider, path, deadline, poll_interval)
        except _AfterCreateError as error:
            raise error.__cause__ from None
        except GitHubDeadlineError as error:
            observed, observed_at = self.ledger.last_poll(key)
            observed.update(error.surfaces)
            return self._finish(row, provider, path, "timeout", "deadline", observed, observed_at=observed_at)
        except (GitHubError, OSError, ValueError, subprocess.SubprocessError) as error:
            if isinstance(error, subprocess.CalledProcessError):
                # The command line and output can carry a user's Git details.
                message = f"Git command failed with exit code {error.returncode}"
            elif isinstance(error, subprocess.TimeoutExpired):
                message = "Git command exceeded its network timeout"
            else:
                message = str(error)
            observed, observed_at = self.ledger.last_poll(key)
            if isinstance(error, GitHubError):
                observed.update(error.surfaces)
            return self._finish(row, provider, path, "error", "operation_error", observed, message, observed_at=observed_at)
        finally:
            self.github.on_retry = previous_retry

    def _poll(self, row, provider, path, deadline, interval):
        key = attempt_key(row)
        observed, observed_at = self.ledger.last_poll(key)
        while self.clock() < deadline:
            row = self.ledger.count(key, self.now(), "poll_count", "poll")
            if row["status"] in TERMINAL:
                return row
            try:
                observed.update(self.github.capture(
                    row["repo_full_name"], row["pr_number"], row["head_sha"], deadline=deadline,
                    surfaces=provider.get("output_surfaces", SURFACES),
                ))
            except GitHubDeadlineError as error:
                observed.update(error.surfaces)
                break
            except GitHubError as error:
                observed.update(error.surfaces)
                return self._finish(row, provider, path, "error", "capture_error", observed, str(error),
                                    observed_at=observed_at)
            observed_epoch = self.clock()
            if observed_epoch >= deadline:
                break
            observed_at = utc(observed_epoch)
            self.ledger.checkpoint(key, observed, observed_at)
            status, signal = self._signal(row, provider, observed)
            if status:
                return self._finish(row, provider, path, status, signal, observed, observed_at=observed_at)
            self.sleep(min(interval, max(0, deadline - self.clock())))
        return self._finish(row, provider, path, "timeout", "deadline", observed, observed_at=observed_at)

    def _signal(self, row, provider, surfaces):
        return classify(provider, surfaces, pr_number=row["pr_number"], since=row["started_at"],
                        check_attribution_ambiguous=self._shared_head(row))

    def _shared_head(self, row):
        return bool(row["is_repeat"]) or any(
            attempt_key(other) != attempt_key(row)
            and (other["repo_full_name"].casefold(), other["head_sha"]) == (row["repo_full_name"].casefold(), row["head_sha"])
            for other in self.ledger.attempts()
        )

    def _finish(self, row, provider, path, status, kind, observed, error=None, *, observed_at=None):
        row = self.ledger.get(attempt_key(row))
        if row["status"] in TERMINAL:
            return row
        ambiguous = bool(matching_checks(provider, observed)) and self._shared_head(row)
        values = {
            "status": status, "terminal_signal_kind": kind,
            "completed_at": observed_at if observed_at and status in {"completed", "quota_stop"} else self.now(),
            "check_attribution_ambiguous": int(ambiguous), "last_error": error,
            "artifact_path": path.as_posix(),
        }
        title, body, _ = self.config.pr_content(row["case_id"], row["condition"])
        metadata = {
            **row, **values,
            "last_observed_at": observed_at,
            "pr_title": title,
            "pr_body": body if hash_body(body) == row["pr_body_sha256"] else None,
            "attribution_note": CHECK_ATTRIBUTION_NOTE if ambiguous else None,
        }
        try:
            write_capture(self.root / path, {"metadata": metadata,
                                           "surfaces": {name: observed.get(name, []) for name in SURFACES}})
        except FileExistsError:
            return self._adopt_capture(row, path)
        return self.ledger.update(attempt_key(row), self.now(), status, expected=ACTIVE, **values)

    def _adopt_capture(self, row, path):
        data = json.loads((self.root / path).read_bytes())
        saved = data["metadata"]
        if any(saved.get(pin) != row[pin] for pin in CAPTURE_PINS):
            raise ValueError(f"Existing immutable capture does not match the pinned attempt: {path}")
        status = saved["status"]
        if status not in TERMINAL:
            raise ValueError(f"Existing capture has an invalid terminal status: {path}")
        fields = ("completed_at", "terminal_signal_kind", "check_attribution_ambiguous", "last_error")
        return self.ledger.update(
            attempt_key(row), self.now(), "capture_recovered", expected=ACTIVE,
            status=status, artifact_path=path.as_posix(), **{field: saved[field] for field in fields},
        )
