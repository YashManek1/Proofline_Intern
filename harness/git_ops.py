"""Push only the pinned pilot commits to explicit sandbox branch refs."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .config import validate_repo_name


BASE_REF = "refs/remotes/upstream/pilot/base"
PILOT_CASE = re.compile(r"refs/remotes/upstream/pilot/([0-9]{2})")
HEAD_BRANCH = re.compile(r"bench/(?:code-only|with-snapshot)/([0-9]{2})/r[1-9][0-9]*")
SHA = re.compile(r"[0-9a-f]{40}")


class GitOps:
    def __init__(self, root: Path, runner=subprocess.run):
        self.root = Path(root)
        self.runner = runner

    def _git(self, *args: str) -> str:
        result = self.runner(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True,
            encoding="utf-8", timeout=30, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return result.stdout.strip()

    def _commit(self, source_ref: str) -> str:
        return self._git("rev-parse", "--verify", f"{source_ref}^{{commit}}")

    def _require_pin(self, source_ref: str, sha: str) -> None:
        if not SHA.fullmatch(sha):
            raise ValueError(f"expected a full Git commit SHA, got {sha!r}")
        actual = self._commit(source_ref)
        if actual != sha:
            raise ValueError(f"{source_ref} points to {actual}, expected {sha}")

    def _remote_sha(self, url: str, destination: str) -> str | None:
        result = self._git("ls-remote", "--refs", url, destination)
        for row in result.splitlines():
            sha, _, ref = row.partition("\t")
            if ref == destination:
                return sha
        return None

    def _push(self, url: str, sha: str, destination: str) -> None:
        existing = self._remote_sha(url, destination)
        if existing == sha:
            return
        if existing is not None:
            raise ValueError(f"{url} {destination} points to {existing}, expected {sha}")
        # The empty lease guards branch creation against a concurrent push.
        try:
            self._git(
                "push", "--no-follow-tags", "--recurse-submodules=no",
                f"--force-with-lease={destination}:", url, f"{sha}:{destination}",
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # Another invocation or a lost response may have created it.
            if self._remote_sha(url, destination) != sha:
                raise

    def push_base(self, repo: str, source_branch: str, base_sha: str) -> None:
        url = f"https://github.com/{validate_repo_name(repo)}.git"
        source_ref = _upstream_ref(source_branch)
        if source_ref != BASE_REF:
            raise ValueError(f"sandbox main must use {BASE_REF}, got {source_branch!r}")
        self._require_pin(source_ref, base_sha)
        self._push(url, base_sha, "refs/heads/main")

    def push_head(self, repo: str, source_branch: str, head_sha: str, head_branch: str) -> None:
        url = f"https://github.com/{validate_repo_name(repo)}.git"
        source_ref = _upstream_ref(source_branch)
        source_case = PILOT_CASE.fullmatch(source_ref)
        destination_case = HEAD_BRANCH.fullmatch(head_branch)
        if not source_case or not destination_case or source_case[1] != destination_case[1]:
            raise ValueError(
                f"pilot source and destination must name the same case: "
                f"{source_branch!r}, {head_branch!r}"
            )
        self._require_pin(source_ref, head_sha)
        base_sha = self._commit(BASE_REF)
        if self._git("rev-list", "--parents", "-n", "1", head_sha).split() != [head_sha, base_sha]:
            raise ValueError(f"{source_ref} must have {BASE_REF} as its sole parent")
        remote_base = self._remote_sha(url, "refs/heads/main")
        if remote_base != base_sha:
            raise ValueError(f"{repo} main is at {remote_base or 'no commit'}, expected {base_sha}")
        self._push(url, head_sha, f"refs/heads/{head_branch}")


def _upstream_ref(source_branch: str) -> str:
    if source_branch.startswith("pilot/"):
        return f"refs/remotes/upstream/{source_branch}"
    if source_branch.startswith("upstream/"):
        return f"refs/remotes/{source_branch}"
    return source_branch
