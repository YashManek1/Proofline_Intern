"""Export blinded review sources and join completed grades to their receipts."""

from __future__ import annotations

import hashlib
import html
import json
import random
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from .capture import normalized_items, source_identity
from .ledger import KEY_FIELDS, attempt_key, write_json


MAP_PATH = Path(".bench/blind_map.json")
TEMPLATE_PATH = Path("artifacts/grades/grades_template.json")
CONTEXT_CASES = {"04", "05", "06"}
CONTROL_CASES = {"07", "08"}
RECEIPT_PINS = ("base_sha", "head_sha", "rubric_commit_sha", "rubric_sha256")
CLAIM_FLAGS = (
    "mechanism_accurate", "scope_accurate", "missing_deployment_fact_named", "is_valid_extra",
)
URL = re.compile(
    r"(?:https?://|ssh://|git://|git@github\.com:|(?<![\w.])(?:[\w-]+\.)*"
    r"(?:github\.com|githubusercontent\.com|github\.io)(?:/|\b))"
    r"[^\s<>\[\](){}\"'`]*",
    re.IGNORECASE,
)
UUID = r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"
METADATA_LINE = r"^[ \t]*(?:[-*+][ \t]+)?\*{{0,2}}(?:{})\*{{0,2}}[ \t]*:[^\r\n]*(?:\r?\n|$)"
RUN_ID_LINE = re.compile(METADATA_LINE.format(r"run[ \t]+(?:id|uuid)"), re.IGNORECASE | re.MULTILINE)
TIMING_LINE = re.compile(METADATA_LINE.format(
    r"(?:started|completed|finished|ended)(?:[ \t]+at)?|duration|elapsed(?: time)?|"
    r"(?:start|end|wall|execution|total) time|time taken|runtime"
), re.IGNORECASE | re.MULTILINE)
MARKDOWN_TABLE = re.compile(
    r"^(?P<header>[^\r\n]*\|[^\r\n]*)\r?\n"
    r"[ \t]*\|?[ \t]*:?-{3,}:?(?:[ \t]*\|[ \t]*:?-{3,}:?)+[ \t]*\|?[ \t]*(?:\r?\n|$)"
    r"(?:[^\r\n]*\|[^\r\n]*(?:\r?\n|$))*",
    re.MULTILINE,
)
TIMING_COLUMNS = {"time", "duration", "elapsed", "elapsed time", "time taken", "runtime",
                  "started", "started at", "completed", "completed at", "start time", "end time"}
WORKFLOW_COLUMNS = {"step", "stage", "phase", "task", "status", "operation", "check", "action"}


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def artifact_file(root: Path, artifact_path: str) -> Path:
    path = root / artifact_path
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Capture path is outside the benchmark workspace: {artifact_path}")
    return path


def _receipt(root: Path, attempt: dict) -> tuple[dict, str]:
    if not attempt.get("artifact_path"):
        raise ValueError(f"Missing capture path for {attempt_key(attempt)}")
    path = artifact_file(root, attempt["artifact_path"])
    try:
        data = path.read_bytes()
        payload = json.loads(data.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read capture {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object in capture {path}")
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict) or not isinstance(payload.get("surfaces"), dict):
        raise ValueError(f"Capture lacks metadata or surfaces: {path}")
    for field in KEY_FIELDS + RECEIPT_PINS + ("pr_number", "pr_url", "repo_full_name", "status"):
        if field in metadata and field in attempt and metadata[field] != attempt[field]:
            raise ValueError(f"Capture {path} disagrees with ledger on {field}")
    return payload, hashlib.sha256(data).hexdigest()


def _mask_pattern(terms: set[str]) -> str:
    alternatives = sorted(terms - {""}, key=lambda term: (-len(term), term))
    return "|".join(map(re.escape, alternatives)) or r"(?!)"


def _canonical_text(text: str) -> str:
    decoded = unicodedata.normalize("NFKC", html.unescape(text))
    return re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]|\\(?=[][\\*_`<>~-])", "", decoded)


def _without_timing_table(match: re.Match[str]) -> str:
    columns = {column.strip(" \t*`").casefold() for column in match["header"].split("|")}
    return "" if columns & TIMING_COLUMNS and columns & WORKFLOW_COLUMNS else match[0]


def _redactor(providers: dict, attempts: list[dict]):
    provider_terms = set(providers)
    repo_names = {attempt.get("repo_full_name") or "" for attempt in attempts}
    for provider in providers.values():
        provider_terms.update(provider.get("bot_logins", []))
        provider_terms.update((provider.get("provider_id", ""), provider.get("display_name", "")))
        repo_names.update(provider.get("repos", {}).values())
    repo_terms = repo_names | {name.rsplit("/", 1)[-1] for name in repo_names if name}
    repo_pattern = _mask_pattern({_canonical_text(term) for term in repo_terms if term})
    provider_pattern = _mask_pattern({_canonical_text(term) for term in provider_terms if term})
    pattern = re.compile(
        f"(?P<URL>{URL.pattern})|(?P<UUID>{UUID})|(?P<REPO>{repo_pattern})|(?P<PROVIDER>{provider_pattern})",
        re.IGNORECASE,
    )

    def redact(text: str, surface: str) -> str:
        text = _canonical_text(text)
        if re.search(r"%[0-9a-fA-F]{2}", text):
            text = _canonical_text(unquote(text))
        text = RUN_ID_LINE.sub("", text)
        if surface == "check_runs":
            text = MARKDOWN_TABLE.sub(_without_timing_table, text)
            text = TIMING_LINE.sub("", text)
        return pattern.sub(lambda match: f"[REDACTED_{match.lastgroup}]", text).strip()

    return redact


def _packet_id(mapping: dict) -> str:
    data = json.dumps(mapping, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def blind_export(root: Path, attempts: list[dict], providers: dict, output: Path, seed=42) -> dict:
    """Write an anonymous packet, starter grade worksheet, and private assignment."""
    output = root / output
    if output.resolve() in {(root / MAP_PATH).resolve(), (root / TEMPLATE_PATH).resolve()}:
        raise ValueError("Blind packet output must differ from the private map and grading template")
    redact = _redactor(providers, attempts)
    completed = sorted((row for row in attempts if row["status"] == "completed"), key=attempt_key)
    random.Random(seed).shuffle(completed)
    mapping, items, grades = {}, [], []
    for number, attempt in enumerate(completed, 1):
        provider = providers.get(attempt["provider_id"])
        if provider is None:
            raise ValueError(f"No configuration for provider {attempt['provider_id']}")
        receipt, digest = _receipt(root, attempt)
        item_id = f"item_{number:03d}"
        case_id, condition = attempt["case_id"], attempt["condition"]
        item = {"item_id": item_id, "case_id": case_id, "condition": condition}
        sources, private_sources, starter_claims = [], {}, []
        for source in normalized_items(
            provider, receipt["surfaces"], pr_number=attempt.get("pr_number"),
            since=attempt.get("started_at"),
            check_attribution_ambiguous=bool(attempt.get("check_attribution_ambiguous")),
        ):
            excerpt = redact(source["text"], source["surface"])
            if not excerpt:
                continue
            source_number = len(sources) + 1
            source_id = f"source_{source_number:03d}"
            private_sources[source_id] = source
            sources.append({"source_id": source_id, "surface": source["surface"], "text": excerpt})
            starter_claims.append({
                "claim_id": f"claim_{source_number:03d}", "source_ids": [source_id], "excerpt": excerpt,
                "verdict": None, **dict.fromkeys(CLAIM_FLAGS), "note": "",
            })
        mapping[item_id] = {
            **{field: attempt[field] for field in KEY_FIELDS},
            "artifact_path": attempt["artifact_path"], "artifact_sha256": digest,
            "sources": private_sources,
        }
        items.append({**item, "sources": sources})
        grades.append({
            **item, "layer_1_operational_outcome": "completed",
            "snapshot_consumed": "unclear" if condition == "with_snapshot" else "n/a",
            "layer_2_claims": starter_claims,
            "layer_3_expected_finding_recall": "n/a" if case_id in CONTROL_CASES else None,
            "site_attribution": None if condition == "with_snapshot" and case_id in CONTEXT_CASES else "n/a",
        })
    packet_id = _packet_id(mapping)
    packet = {"packet_id": packet_id, "items": items}
    write_json(root / MAP_PATH, mapping)
    write_json(root / TEMPLATE_PATH, {
        "packet_id": packet_id,
        "instructions": "Keep one entry per distinct actionable claim. Split, merge, or remove starter rows as needed. "
        "Keep the relevant source IDs and quote the evidence in excerpt.",
        "items": grades,
    })
    write_json(output, packet)
    return packet


def _string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid(value: object, choices: set[str]) -> bool:
    return isinstance(value, str) and value in choices


def _record_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(record, dict) for record in value)


def _validated_claims(item: dict, attempt: dict) -> list[dict]:
    item_id = item["item_id"]
    case_id, condition = attempt["case_id"], attempt["condition"]
    if (item.get("case_id"), item.get("condition")) != (case_id, condition):
        raise ValueError(f"{item_id} case_id/condition disagree with the capture")
    choices = {
        "layer_1_operational_outcome": {attempt["status"]},
        "snapshot_consumed": {"yes", "no", "unclear"} if condition == "with_snapshot" else {"n/a"},
        "layer_3_expected_finding_recall": {"n/a"} if case_id in CONTROL_CASES else {"hit", "partial", "missed"},
        "site_attribution": {"exact", "partial", "wrong", "missing"}
        if condition == "with_snapshot" and case_id in CONTEXT_CASES else {"n/a"},
    }
    for field, allowed in choices.items():
        if not _valid(item.get(field), allowed):
            raise ValueError(f"{item_id} {field} must be one of {', '.join(sorted(allowed))}")
    claims = item.get("layer_2_claims")
    if not _record_list(claims):
        raise ValueError(f"{item_id} layer_2_claims must be a list of claim objects")
    claim_ids = set()
    for claim in claims:
        claim_id = claim.get("claim_id")
        label = f"{item_id} claim {claim_id!r}"
        if not _string(claim_id) or claim_id in claim_ids:
            raise ValueError(f"{label} requires a unique non-empty claim_id")
        claim_ids.add(claim_id)
        if not _string(claim.get("excerpt")) or not isinstance(claim.get("note"), str):
            raise ValueError(f"{label} requires a non-empty excerpt and text note")
        if not _valid(claim.get("verdict"), {"supported", "contradicted", "unsupported"}):
            raise ValueError(f"{label} has an invalid verdict")
        if any(type(claim.get(field)) is not bool for field in CLAIM_FLAGS):
            raise ValueError(f"{label} requires boolean values for {', '.join(CLAIM_FLAGS)}")
        if claim["is_valid_extra"] and claim["verdict"] != "supported":
            raise ValueError(f"{label} must be supported to count as a valid extra")
        source_ids = claim.get("source_ids")
        if (not isinstance(source_ids, list) or not source_ids or not all(map(_string, source_ids))
                or len(source_ids) != len(set(source_ids))):
            raise ValueError(f"{label} requires one or more distinct source IDs")
    return claims


def _grade_items(payload: dict) -> list[dict]:
    items = payload.get("items")
    if not _record_list(items):
        raise ValueError("Grades must contain an items list of grade objects")
    seen = set()
    for item in items:
        item_id = item.get("item_id")
        if not _string(item_id) or item_id in seen:
            raise ValueError(f"Missing or duplicate grading item ID: {item_id!r}")
        seen.add(item_id)
    return items


def _source_locations(receipt):
    return {
        (surface, *source_identity(surface, raw_item))
        for surface, raw_items in receipt["surfaces"].items()
        for raw_item in raw_items
    }


def _verify_sources(item_id, sources, locations):
    for source in sources:
        location = (source.get("surface"), source.get("id"), source.get("url"))
        if location not in locations:
            raise ValueError(f"{item_id} source ID or URL disagrees with the immutable capture")


def _unblind(root: Path, attempts: list[dict], grades: dict) -> dict:
    mapping = read_json(root / MAP_PATH)
    packet_id = _packet_id(mapping)
    if grades.get("packet_id") != packet_id:
        raise ValueError("Grades packet_id does not match the private blind map")
    attempts_by_key = {attempt_key(row): row for row in attempts}
    items = []
    for item in _grade_items(grades):
        item_id = item["item_id"]
        entry = mapping.get(item_id)
        attempt = attempts_by_key.get(attempt_key(entry)) if entry else None
        if not attempt or attempt["status"] != "completed" or attempt.get("artifact_path") != entry["artifact_path"]:
            raise ValueError(f"{item_id} does not match a completed attempt and capture in the ledger")
        receipt, digest = _receipt(root, attempt)
        if digest != entry["artifact_sha256"]:
            raise ValueError(f"{item_id} capture bytes changed after blind export")
        claims = []
        locations = _source_locations(receipt)
        for claim in _validated_claims(item, attempt):
            source_ids = claim["source_ids"]
            if any(source_id not in entry["sources"] for source_id in source_ids):
                raise ValueError(f"{item_id} claim {claim['claim_id']} references an unknown source ID")
            sources = [{"source_id": source_id, **entry["sources"][source_id]} for source_id in source_ids]
            _verify_sources(item_id, sources, locations)
            claims.append({**claim, "sources": sources})
        provenance = {
            field: attempt.get(field) for field in (
                *KEY_FIELDS, *RECEIPT_PINS, "artifact_path", "snapshot_supplied", "pr_url",
            )
        }
        items.append({**item, **provenance, "artifact_sha256": digest, "layer_2_claims": claims})
    return {"packet_id": packet_id, "items": items}


def unblind_grades(root: Path, attempts: list[dict], grades_path: Path, output: Path) -> dict:
    """Validate a worksheet and write source-linked grade records."""
    output = root / output
    if output.resolve() in {(root / MAP_PATH).resolve(), (root / TEMPLATE_PATH).resolve()}:
        raise ValueError("Unblinded grade output must differ from the private map and grading template")
    result = _unblind(root, attempts, read_json(root / grades_path))
    write_json(output, result)
    return result


def report_grades(root: Path, attempts: list[dict], path: Path | None) -> dict:
    """Index submitted grades by ledger identity for reporting."""
    if path is None:
        return {}
    payload = read_json(root / path)
    items = _grade_items(payload)
    if items and not any("provider_id" in item for item in items):
        items = _unblind(root, attempts, payload)["items"]
    attempts_by_key = {attempt_key(row): row for row in attempts}
    grades = {}
    for item in items:
        item_id = item["item_id"]
        if (any(not _string(item.get(field)) for field in KEY_FIELDS[:-1])
                or type(item.get("run_id")) is not int):
            raise ValueError(f"{item_id} requires an unblinded attempt identity")
        key = attempt_key(item)
        attempt = attempts_by_key.get(key)
        if not attempt or attempt["status"] != "completed" or key in grades:
            raise ValueError(f"{item_id} does not identify a unique completed ledger attempt")
        for field in (*RECEIPT_PINS, "artifact_path", "snapshot_supplied", "pr_url"):
            if item.get(field) != attempt.get(field):
                raise ValueError(f"{item_id} disagrees with ledger on {field}")
        receipt, digest = _receipt(root, attempt)
        if digest != item.get("artifact_sha256"):
            raise ValueError(f"{item_id} capture bytes disagree with the submitted grade")
        locations = _source_locations(receipt)
        for claim in _validated_claims(item, attempt):
            sources = claim.get("sources")
            if not _record_list(sources) or [source.get("source_id") for source in sources] != claim["source_ids"]:
                raise ValueError(f"{item_id} claim {claim['claim_id']} has invalid unblinded sources")
            _verify_sources(item_id, sources, locations)
        grades[key] = item
    return grades
