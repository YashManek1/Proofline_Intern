"""Classify reviewer signals and publish immutable raw observations."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .github_client import SURFACES


_PR_SCOPED = ("reviews", "inline_comments", "issue_comments")
_SUBSTANTIVE = {
    "reviews": "substantive_review",
    "inline_comments": "inline_comment",
    "issue_comments": "substantive_issue_comment",
    "check_runs": "completed_check_run",
}
_SIGNAL_PRIORITY = {
    "quota_notice": 0,
    "provider_error": 1,
    "inline_comment": 2,
    "substantive_review": 3,
    "substantive_issue_comment": 4,
    "explicit_no_findings": 5,
    "completed_check_run": 6,
}
_HEADINGS = re.compile(r"^(#{1,6})[ \t]+(.+)$", re.MULTILINE)
_FINDING_HEADING = re.compile(
    r"^[^\w]*(?:(?:potential|open|review|security|critical|high|medium|low|priority)\s+)*"
    r"(?:findings?|issues?|actionable comments?|security concerns?|bugs?|warnings?|recommendations?)"
    r"(?:\s*(?:\(\d+\)|:\s*\d+))?[^\w]*$",
    re.IGNORECASE,
)


def _contains(value: str | None, patterns: list[str]) -> bool:
    candidate = (value or "").casefold()
    return any(pattern and pattern.casefold() in candidate for pattern in patterns)


def _provider_items(provider: dict, surfaces: dict, surface: str):
    if surface not in provider.get("output_surfaces", SURFACES):
        return
    logins = provider.get("bot_logins", [])
    check_names = provider.get("check_run_names", [])
    for item in surfaces.get(surface, []):
        if surface == "check_runs":
            matched = _contains(item.get("name"), check_names)
        elif surface == "statuses":
            matched = (_contains(item.get("context"), check_names + logins)
                       or _contains((item.get("creator") or {}).get("login"), logins))
        else:
            matched = _contains((item.get("user") or {}).get("login"), logins)
        if matched:
            yield item


def matching_checks(provider: dict, surfaces: dict) -> list[dict]:
    return list(_provider_items(provider, surfaces, "check_runs"))


def _utc(value: str | datetime | None) -> datetime | None:
    if isinstance(value, str):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _attributable(surface, item, pr_number, since, ambiguous):
    if surface in _PR_SCOPED:
        return True
    references = {pr.get("number") for pr in item.get("pull_requests") or [] if pr.get("number") is not None}
    if references and pr_number is not None and pr_number not in references:
        return False
    if surface == "check_runs":
        observed = _utc(item.get("started_at")) or _utc(item.get("completed_at"))
    else:
        observed = _utc(item.get("created_at")) or _utc(item.get("updated_at"))
    if observed is not None and since is not None and observed < since:
        return False
    if not ambiguous:
        return True
    # A sole PR reference provides direct attribution even if a timestamp is absent.
    if references:
        return pr_number is not None and references == {pr_number}
    return observed is not None and since is not None


def _matches(text: str, signals: dict, key: str) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE | re.MULTILINE) for pattern in signals.get(key, []))


def _join_text(*parts) -> str:
    return "\n\n".join(dict.fromkeys(part.strip() for part in parts if isinstance(part, str) and part.strip()))


def _visible(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()


def _finding_sections(text: str) -> str:
    headings = list(_HEADINGS.finditer(text))
    sections = []
    section_end = 0
    for index, heading in enumerate(headings):
        if heading.start() < section_end or not _FINDING_HEADING.fullmatch(heading[2]):
            continue
        section_end = next(
            (later.start() for later in headings[index + 1:] if len(later[1]) <= len(heading[1])), len(text),
        )
        if text[heading.end():section_end].strip():
            sections.append(text[heading.start():section_end].strip())
    return _join_text(*sections)


def _item_signal(surface: str, item: dict, signals: dict) -> tuple[str | None, str]:
    if surface == "reviews" and (item.get("state") or "").upper() == "PENDING":
        return None, ""

    if surface == "check_runs":
        output = item.get("output") or {}
        content = _visible(_join_text(output.get("summary"), output.get("text")))
        check_output = _visible(_join_text(output.get("title"), content))
        text = _join_text(item.get("name"), check_output)
    elif surface == "statuses":
        text = _visible(_join_text(item.get("description")))
    else:
        text = _visible(_join_text(item.get("body")))

    if text and _matches(text, signals, "quota_stop_patterns"):
        return "quota_notice", text
    if text and _matches(text, signals, "error_patterns"):
        return "provider_error", text
    if surface == "issue_comments" and _contains(item.get("body"), signals.get("nonterminal_issue_comment_markers", [])):
        return None, ""
    if surface == "statuses" or _matches(text, signals, "in_progress_patterns"):
        return None, ""
    if surface == "check_runs" and (
        (item.get("status") or "").lower() != "completed"
        or (item.get("conclusion") or "").lower() not in signals.get("completion_check_conclusions", [])
    ):
        return None, ""
    count_pattern = signals.get("actionable_review_count_pattern")
    if surface == "reviews" and count_pattern:
        count = re.search(count_pattern, text, re.IGNORECASE | re.MULTILINE)
        if count:
            return ("explicit_no_findings" if int(count[1]) == 0 else "substantive_review"), text
    if text and _matches(text, signals, "explicit_no_findings_patterns"):
        if surface == "check_runs" and _matches(check_output, signals, "explicit_no_findings_patterns"):
            text = check_output
        return "explicit_no_findings", text
    if _matches(text, signals, "summary_only_patterns"):
        findings = _finding_sections(text)
        return (_SUBSTANTIVE[surface], findings) if findings else (None, "")
    if surface == "check_runs":
        return "completed_check_run", content
    return (_SUBSTANTIVE[surface], text) if text else (None, "")


def _signals(provider, surfaces, pr_number, since, ambiguous):
    since = _utc(since)
    if since is not None:
        # GitHub's check and commit status timestamps have whole-second precision.
        since = since.replace(microsecond=0)
    config = provider.get("terminal_signals", {})
    for surface in SURFACES:
        for item in _provider_items(provider, surfaces, surface):
            if _attributable(surface, item, pr_number, since, ambiguous):
                kind, text = _item_signal(surface, item, config)
                if kind is not None:
                    yield kind, surface, item, text


def classify(provider: dict, surfaces: dict, *, pr_number=None, since=None,
             check_attribution_ambiguous=False) -> tuple[str | None, str | None]:
    """Return the strongest observed terminal signal, if present."""
    policy = provider.get("terminal_signals", {})
    signals = list(_signals(provider, surfaces, pr_number, since, check_attribution_ambiguous))
    eligible = policy.get("completion_surfaces", SURFACES)
    match = min((signal for signal in signals
                 if signal[1] in eligible or signal[0] in {"quota_notice", "provider_error"}),
                key=lambda signal: _SIGNAL_PRIORITY[signal[0]], default=None)
    if match is None:
        return None, None
    kind = match[0]
    status = {"quota_notice": "quota_stop", "provider_error": "error"}.get(kind, "completed")
    count_pattern = policy.get("actionable_review_count_pattern")
    if status == "completed" and count_pattern and "inline_comments" in provider.get("output_surfaces", SURFACES):
        counts = (int(found[1]) for _, surface, _, text in signals if surface == "reviews"
                  for found in re.finditer(count_pattern, text, re.IGNORECASE | re.MULTILINE))
        inline_count = sum(surface == "inline_comments" for _, surface, _, _ in signals)
        if inline_count < max(counts, default=0):
            return None, None
    return status, kind


def source_identity(surface, item):
    source_id = item.get("id")
    if source_id is None:
        source_id = hashlib.sha256(json.dumps(item, sort_keys=True).encode("utf-8")).hexdigest()
    return f"{surface}:{source_id}", item.get("html_url") or item.get("details_url") or item.get("url")


def normalized_items(provider: dict, surfaces: dict, *, pr_number=None, since=None,
                     check_attribution_ambiguous=False) -> list[dict]:
    """Extract the provider's attributable grading text and source identities."""
    items = []
    seen = set()
    for kind, surface, item, text in _signals(provider, surfaces, pr_number, since, check_attribution_ambiguous):
        if not text or kind in {"quota_notice", "provider_error"}:
            continue
        item_id, url = source_identity(surface, item)
        if item_id not in seen:
            items.append({"id": item_id, "text": text, "url": url, "surface": surface})
            seen.add(item_id)
    return items


def write_capture(path: Path, payload: dict) -> None:
    """Atomically publish a capture once, including across concurrent writers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        # Use an atomic operation that fails when the destination exists.
        if os.name == "nt":
            os.rename(temp, path)
        else:
            os.link(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
