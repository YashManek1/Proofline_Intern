"""GitHub REST access for the benchmark's private sandbox repositories."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_URL = "https://api.github.com"
SURFACES = ("reviews", "inline_comments", "issue_comments", "check_runs", "statuses")


class GitHubError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.surfaces: dict[str, list[dict]] = {}


class GitHubDeadlineError(GitHubError):
    """The review deadline prevents another request or retry."""


def _is_api_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc.lower() == "api.github.com"


class _ApiRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() != "GET" or not _is_api_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _gh_token(timeout: float) -> str:
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def _repo_route(repo: str) -> str:
    parts = repo.split("/")
    if len(parts) != 2 or any(not part or part in {".", ".."} for part in parts):
        raise GitHubError("Expected a GitHub repository in owner/name format")
    return "/repos/" + "/".join(quote(part, safe="") for part in parts)


def _retry_delay(status, headers, body, attempt, now):
    if status is None:
        return 2**attempt
    server_error = 500 <= status <= 599
    rate_limited = status == 429 or (
        status == 403 and (
            "retry-after" in headers
            or headers.get("x-ratelimit-remaining") == "0"
            or b"rate limit" in body.lower()
        )
    )
    if not rate_limited and not server_error:
        return None
    retry_after = headers.get("retry-after")
    if retry_after is not None:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - now
            except (TypeError, ValueError, OverflowError):
                seconds = math.inf
        if math.isfinite(seconds):
            return max(2**attempt, seconds)
    if server_error:
        return 2**attempt
    if headers.get("x-ratelimit-remaining") == "0":
        try:
            return max(2**attempt, int(headers["x-ratelimit-reset"]) - now + 1)
        except (KeyError, ValueError):
            pass
    return 60 * 2**attempt


def _next_url(current: str, link: str) -> str | None:
    for reference, parameters in re.findall(r"<([^>]+)>([^<]*)", link):
        relation = re.search(r';\s*rel\s*=\s*(?:"([^"]+)"|([^;,\s]+))', parameters, re.I)
        if relation and "next" in (relation[1] or relation[2]).split():
            return urljoin(current, reference)
    return None


class GitHubClient:
    """An injected transport receives (method, URL, headers, body) and returns
    (HTTP status, headers, body). Deadlines are UTC epoch seconds.
    """

    def __init__(self, transport=None, token=None, sleep=time.sleep, on_retry=None, clock=time.time):
        self.transport = transport
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self.sleep = sleep
        self.on_retry = on_retry
        self.clock = clock
        self.opener = build_opener(_ApiRedirects()) if transport is None else None

    def _send(self, method, url, headers, body, timeout):
        if self.transport is not None:
            return self.transport(method, url, headers, body)
        request = Request(url, data=body, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            return response.code, dict(response.headers.items()), response.read()

    def _request(self, method, url, payload=None, *, deadline=None):
        if not _is_api_url(url):
            raise GitHubError("GitHub REST links must point to https://api.github.com")
        path = urlsplit(url).path
        remaining = 30 if deadline is None else deadline - self.clock()
        if remaining <= 0:
            raise GitHubDeadlineError(f"Review deadline reached before GitHub {method} {path}")
        if self.transport is None and not self.token:
            self.token = _gh_token(min(10, remaining))
            if deadline is not None and self.clock() >= deadline:
                raise GitHubDeadlineError(f"Review deadline reached before GitHub {method} {path}")
            if not self.token:
                raise GitHubError("Set GITHUB_TOKEN or authenticate with gh auth login")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "proofline-benchmark-harness",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        for attempt in range(4):
            remaining = 30 if deadline is None else deadline - self.clock()
            if remaining <= 0:
                raise GitHubDeadlineError(f"Review deadline reached before GitHub {method} {path}")
            try:
                status, raw_headers, raw_body = self._send(method, url, headers, body, min(30, remaining))
                response_headers = {key.lower(): value for key, value in raw_headers.items()}
            except (OSError, HTTPException):
                status, response_headers, raw_body = None, {}, b""

            if status is not None and 200 <= status < 300:
                try:
                    return json.loads(raw_body) if raw_body else None, response_headers
                except (ValueError, UnicodeError):
                    raise GitHubError(f"Invalid JSON from GitHub {method} {path}", status=status) from None
            if deadline is not None and self.clock() >= deadline:
                raise GitHubDeadlineError(f"Review deadline reached during GitHub {method} {path}", status=status)

            # A lost POST response might mean GitHub already created the object.
            # The runner reconciles mutations against GitHub before trying again.
            delay = _retry_delay(status, response_headers, raw_body, attempt, self.clock())
            if method != "GET" or delay is None or attempt == 3:
                reason = f"HTTP {status}" if status is not None else "transport failure"
                raise GitHubError(f"GitHub {method} {path} failed ({reason})", status=status, retry_after=delay)
            if deadline is not None and self.clock() + delay >= deadline:
                raise GitHubDeadlineError(f"GitHub retry would exceed the review deadline for {path}", status=status)
            if self.on_retry is not None:
                self.on_retry({"method": method, "path": path, "attempt": attempt + 1,
                               "status": status, "delay_seconds": delay})
            self.sleep(delay)

    def _object(self, method, route, payload=None, *, deadline=None):
        data, _ = self._request(method, API_URL + route, payload, deadline=deadline)
        if not isinstance(data, dict):
            raise GitHubError(f"Expected an object from GitHub {method} {route}")
        return data

    def _items(self, route, *, params=None, key=None, deadline=None):
        url = API_URL + route + "?" + urlencode({**(params or {}), "per_page": 100})
        visited = set()
        while url is not None:
            if url in visited:
                raise GitHubError(f"Repeated pagination link from GitHub GET {route}")
            visited.add(url)
            data, headers = self._request("GET", url, deadline=deadline)
            items = data.get(key) if key and isinstance(data, dict) else data
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise GitHubError(f"Expected a list from GitHub GET {route}")
            yield from items
            url = _next_url(url, headers.get("link", ""))

    def get_repo(self, repo, *, deadline=None):
        return self._object("GET", _repo_route(repo), deadline=deadline)

    def find_pr(self, repo, head_branch, base_branch, *, deadline=None):
        owner = repo.split("/", 1)[0]
        candidates = self._items(
            _repo_route(repo) + "/pulls",
            params={"state": "all", "head": f"{owner}:{head_branch}", "base": base_branch},
            deadline=deadline,
        )
        matches = []
        for candidate in candidates:
            head = candidate.get("head") or {}
            base = candidate.get("base") or {}
            head_repo = (head.get("repo") or {}).get("full_name", repo)
            if (head.get("ref", head_branch) == head_branch
                    and base.get("ref", base_branch) == base_branch
                    and head_repo.lower() == repo.lower()):
                matches.append(candidate)
        if len(matches) > 1:
            raise GitHubError(f"Multiple pull requests found for {repo} {head_branch} to {base_branch}")
        return next(iter(matches), None)

    def create_pr(self, repo, title, body, head_branch, base_branch, *, deadline=None):
        return self._object("POST", _repo_route(repo) + "/pulls", {
            "title": title, "body": body, "head": head_branch, "base": base_branch,
        }, deadline=deadline)

    def post_comment(self, repo, pr_number, body, *, deadline=None):
        route = f"{_repo_route(repo)}/issues/{pr_number}/comments"
        return self._object("POST", route, {"body": body}, deadline=deadline)

    def list_issue_comments(self, repo, pr_number, *, deadline=None):
        route = f"{_repo_route(repo)}/issues/{pr_number}/comments"
        return list(self._items(route, deadline=deadline))

    def capture(self, repo, pr_number, head_sha, *, deadline=None, surfaces=SURFACES):
        root = _repo_route(repo)
        pr = f"{root}/pulls/{pr_number}"
        commit = f"{root}/commits/{quote(head_sha, safe='')}"
        routes = (
            (f"{pr}/reviews", None, None),
            (f"{pr}/comments", None, None),
            (f"{root}/issues/{pr_number}/comments", None, None),
            (f"{commit}/check-runs", {"filter": "all"}, "check_runs"),
            (f"{commit}/statuses", None, None),
        )
        requested = set(surfaces)
        collected = {}
        for surface, (route, params, key) in zip(SURFACES, routes):
            if surface not in requested:
                continue
            items = []
            try:
                items.extend(self._items(route, params=params, key=key, deadline=deadline))
            except GitHubError as exc:
                if items:
                    collected[surface] = items
                exc.surfaces = collected
                raise
            collected[surface] = items
        return {surface: collected.get(surface, []) for surface in SURFACES}
