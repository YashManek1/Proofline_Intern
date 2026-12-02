"""Load the benchmark's locked inputs and construct its planned attempts."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path


CONDITION_SLUGS = {"code_only": "code-only", "with_snapshot": "with-snapshot"}
SNAPSHOT_HEADER = "\n\n---\n\n## Deployment context snapshot\n\n"
UPSTREAM_REPO = "prooflinedev/ai-review-benchmarks"
REPO_NAME = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_.-]+")
PROVIDER_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")


def hash_body(body: str) -> str:
    """Hash a PR body after normalizing CRLF line endings."""
    return hashlib.sha256(body.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def validate_repo_name(repo: str) -> str:
    if (
        not isinstance(repo, str)
        or not REPO_NAME.fullmatch(repo)
        or repo.split("/", 1)[1] in {".", ".."}
        or repo.lower().endswith(".git")
    ):
        raise ValueError(f"configure a sandbox repository as OWNER/REPO, got {repo!r}")
    if repo.lower() == UPSTREAM_REPO:
        raise ValueError(f"the upstream repository cannot be used as a sandbox: {repo}")
    return repo


class Config:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        protocol = self.root / "protocol"
        self.manifest = json.loads((protocol / "cases_manifest.json").read_text(encoding="utf-8"))
        registry = json.loads((protocol / "providers.json").read_text(encoding="utf-8"))["providers"]
        self.providers = {provider["provider_id"]: provider for provider in registry}
        if len(self.providers) != len(registry):
            raise ValueError("provider IDs must be unique")
        for provider_id in self.providers:
            if not PROVIDER_ID.fullmatch(provider_id):
                raise ValueError(f"invalid provider ID: {provider_id!r}")

        self.cases = {case["case_id"]: case for case in self.manifest["cases"]}
        self.review_window_seconds = self.manifest["review_window_seconds"]
        self.base_source_branch = f"refs/remotes/upstream/{self.manifest['base_branch']}"
        self.rubric_commit_sha, self.rubric_sha256 = self._rubric_pin(protocol / "rubric.yaml")

    def _rubric_pin(self, path: Path) -> tuple[str, str]:
        relative_path = path.relative_to(self.root).as_posix()
        commit = subprocess.check_output(
            ["git", "log", "-1", "--format=%H", "HEAD", "--", relative_path],
            cwd=self.root,
        ).decode("ascii").strip()
        if not commit:
            raise ValueError(f"Git history does not contain the locked rubric at {relative_path}")
        blob = subprocess.check_output(["git", "show", f"{commit}:{relative_path}"], cwd=self.root)
        current = path.read_bytes()
        if current.replace(b"\r\n", b"\n") != blob.replace(b"\r\n", b"\n"):
            raise ValueError(f"working copy of {relative_path} differs from locked commit {commit}")
        return commit, hashlib.sha256(blob).hexdigest()

    def case_source_branch(self, case_id: str) -> str:
        return f"refs/remotes/upstream/{self.cases[case_id]['branch']}"

    def pr_content(self, case_id: str, condition: str) -> tuple[str, str, str | None]:
        if case_id not in self.cases:
            raise ValueError(f"unknown case: {case_id!r}")
        if condition not in CONDITION_SLUGS:
            raise ValueError(f"unknown condition: {condition!r}")
        case_dir = self.root / "cases" / case_id
        title = (case_dir / "title.txt").read_text(encoding="utf-8").strip()
        body = (case_dir / "body.md").read_text(encoding="utf-8")
        if condition == "code_only":
            return title, body.rstrip() + "\n", None
        if not self.cases[case_id]["has_snapshot"]:
            raise ValueError(f"case {case_id} has no deployment snapshot")
        evidence = (case_dir / "evidence.md").read_text(encoding="utf-8")
        return title, body + SNAPSHOT_HEADER + evidence, hash_body(evidence)

    def _enabled_provider(self, provider_id: str) -> dict:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ValueError(f"unknown provider: {provider_id!r}")
        if not provider["enabled"]:
            raise ValueError(f"provider {provider_id} is disabled")
        return provider

    def validate_live_repo(self, provider_id: str, condition: str) -> str:
        if condition not in CONDITION_SLUGS:
            raise ValueError(f"unknown condition: {condition!r}")
        provider = self._enabled_provider(provider_id)
        repo = validate_repo_name(provider["repos"][condition])
        for other_id, other in self.providers.items():
            if not other["enabled"]:
                continue
            for other_condition, other_repo in other["repos"].items():
                if (other_id, other_condition) != (provider_id, condition) and (
                    other_repo.casefold() == repo.casefold()
                ):
                    raise ValueError(
                        f"sandbox {repo} is shared by {provider_id}/{condition} "
                        f"and {other_id}/{other_condition}"
                    )
        return repo

    def planned_rows(self, provider_ids: Iterable[str] | None = None) -> list[dict]:
        enabled_ids = [
            provider_id for provider_id, provider in self.providers.items() if provider["enabled"]
        ]
        if provider_ids is not None:
            requested = set(provider_ids)
            for provider_id in sorted(requested):
                self._enabled_provider(provider_id)
            enabled_ids = [provider_id for provider_id in enabled_ids if provider_id in requested]

        rows = []
        for condition in self.manifest["conditions"]:
            for provider_id in enabled_ids:
                for case_id in self.manifest["execution_order"]:
                    if condition == "code_only" or self.cases[case_id]["has_snapshot"]:
                        rows.append(self._planned_row(provider_id, case_id, condition, 1))
        for provider_id in enabled_ids:
            if self.providers[provider_id].get("repeats", False):
                for repeat in self.manifest["planned_repeats"]:
                    rows.append(self._planned_row(provider_id, repeat["case_id"], repeat["condition"], 2))
        return rows

    def _planned_row(self, provider_id: str, case_id: str, condition: str, run_id: int) -> dict:
        _, body, evidence_sha256 = self.pr_content(case_id, condition)
        return {
            "provider_id": provider_id,
            "case_id": case_id,
            "condition": condition,
            "run_id": run_id,
            "is_repeat": int(run_id > 1),
            "rubric_commit_sha": self.rubric_commit_sha,
            "rubric_sha256": self.rubric_sha256,
            "repo_full_name": self.providers[provider_id]["repos"][condition],
            "base_branch": "main",
            "head_branch": f"bench/{CONDITION_SLUGS[condition]}/{case_id}/r{run_id}",
            "base_sha": self.manifest["base_sha"],
            "head_sha": self.cases[case_id]["head_sha"],
            "snapshot_supplied": int(condition == "with_snapshot"),
            "evidence_sha256": evidence_sha256,
            "pr_body_sha256": hash_body(body),
        }
