"""Render operational coverage, locked-rubric counts, and evidence links."""

from __future__ import annotations

import html
import os
import re
from itertools import combinations
from pathlib import Path
from urllib.parse import quote, urlsplit

from .grade import CONTEXT_CASES, artifact_file, read_json, report_grades
from .ledger import TERMINAL, attempt_key


CONDITION_CASES = {
    "code_only": tuple(f"{number:02d}" for number in range(1, 9)),
    "with_snapshot": tuple(sorted(CONTEXT_CASES)),
}
PROBES_PATH = Path("artifacts/probes/verification_results.json")
RUBRIC_PATH = Path("protocol/rubric.yaml")
MANIFEST_PATH = Path("protocol/cases_manifest.json")
EMPTY = "—"


def _text(value: object) -> str:
    if value is None or value == "":
        return EMPTY
    text = html.escape(" ".join(str(value).split()), quote=False)
    return text.translate(str.maketrans({
        "\\": "&#92;", "|": "&#124;", "`": "&#96;", "*": "&#42;", "[": "&#91;", "]": "&#93;",
    }))


def _table(headers: tuple | list, rows: list) -> str:
    return "\n".join("| " + " | ".join(map(str, row)) + " |" for row in (
        headers, ["---"] * len(headers), *rows,
    ))


def _local_link(label: str, path: Path, report_dir: Path, line: int | None = None) -> str:
    try:
        target = Path(os.path.relpath(path, report_dir)).as_posix()
    except ValueError:
        target = path.as_posix()
    destination = quote(target, safe="/.") + (f"#L{line}" if line else "")
    return f"[{_text(label)}]({destination})"


def _source_link(label: str, url: str | None) -> str:
    if not isinstance(url, str):
        return f"{_text(label)} (URL unavailable)"
    try:
        parsed = urlsplit(url)
    except ValueError:
        parsed = None
    if not parsed or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return f"{_text(label)} (URL unavailable)"
    destination = quote(url, safe=":/?#@!$&'()*+,;=%[]~-._")
    return f"[{_text(label)}](<{destination}>)"


def _status(attempt: dict | None) -> str:
    return _text(attempt["status"]) if attempt else EMPTY


def _false_alarms(grade: dict) -> tuple[int, int]:
    verdicts = [claim["verdict"] for claim in grade["layer_2_claims"]]
    return verdicts.count("contradicted"), verdicts.count("unsupported")


def _coverage(primaries: dict, providers: list) -> str:
    sections = []
    for condition, cases in CONDITION_CASES.items():
        rows = [(_text(provider), *(_status(primaries.get((provider, case, condition))) for case in cases))
                for provider in providers]
        sections.extend((f"### {condition}", _table(("Provider", *cases), rows)))
    return "\n\n".join(sections)


def _shared_cases(primaries: dict, providers: list, grades: dict) -> str:
    groups = [tuple(providers)] if providers else []
    if len(providers) > 2:
        groups.extend(combinations(providers, 2))
    rows = []
    for group in groups:
        for condition, cases in CONDITION_CASES.items():
            shared = [case for case in cases if all(
                _status(primaries.get((provider, case, condition))) == "completed" for provider in group
            )]
            for provider in group:
                keys = [(provider, case, condition, 1) for case in shared]
                graded = [grades[key] for key in keys if key in grades]
                outcomes = [grade["layer_3_expected_finding_recall"] for grade in graded
                            if grade["layer_3_expected_finding_recall"] != "n/a"]
                contradicted, unsupported = map(sum, zip(*map(_false_alarms, graded))) if graded else (EMPTY, EMPTY)
                extras = sum(claim["is_valid_extra"] for grade in graded for claim in grade["layer_2_claims"])
                rows.append((
                    _text(" + ".join(group)), condition, _text(provider), ", ".join(shared) or EMPTY, len(shared),
                    ", ".join(grade["case_id"] for grade in graded) or EMPTY, len(graded), len(outcomes),
                    *(outcomes.count(value) if outcomes else EMPTY for value in ("hit", "partial", "missed")),
                    contradicted, unsupported, contradicted + unsupported if graded else EMPTY, extras if graded else EMPTY,
                ))
    return _table((
        "Comparison group", "Condition", "Provider", "Shared case IDs", "Shared completed cases", "Graded case IDs",
        "Graded shared cases", "Graded expected findings", "Hits", "Partial", "Missed", "Contradicted", "Unsupported",
        "False alarms", "Valid extras",
    ), rows)


def _deployment_shift(primaries: dict, providers: list, grades: dict) -> str:
    def condition_values(provider: str, case: str, condition: str) -> tuple:
        attempt = primaries.get((provider, case, condition))
        if not attempt:
            return (EMPTY,) * 6
        grade = grades.get(attempt_key(attempt))
        supplied = attempt.get("snapshot_supplied")
        if supplied:
            supplied = "yes" if attempt.get("pr_number") or attempt["status"] == "completed" else "planned"
        else:
            supplied = "no" if supplied is not None else EMPTY
        if grade:
            mechanism = sum(claim["verdict"] == "supported" and claim["mechanism_accurate"]
                            and not claim["is_valid_extra"] for claim in grade["layer_2_claims"])
            consumed = grade["snapshot_consumed"]
            recall = grade["layer_3_expected_finding_recall"]
            site = grade["site_attribution"]
        else:
            missing = "ungraded" if attempt["status"] == "completed" else EMPTY
            consumed = missing if condition == "with_snapshot" else "n/a"
            mechanism, recall, site = missing, missing, missing if condition == "with_snapshot" else "n/a"
        return (_status(attempt), supplied, consumed, mechanism, recall, site)

    rows = [(_text(provider), case, *condition_values(provider, case, "code_only"),
             *condition_values(provider, case, "with_snapshot"))
            for provider in providers for case in sorted(CONTEXT_CASES)]
    return _table((
        "Provider", "Case", *(f"{condition} {field}" for condition in CONDITION_CASES for field in (
            "outcome", "snapshot_supplied", "snapshot_consumed", "accurate mechanisms", "expected finding", "site attribution",
        )),
    ), rows)


def _repeatability(primaries: dict, repeats: list[dict], grades: dict) -> str:
    rows = []
    for repeat in repeats:
        provider, case, condition, run_id = attempt_key(repeat)
        primary = primaries.get((provider, case, condition))
        first, second = grades.get((provider, case, condition, 1)), grades.get(attempt_key(repeat))
        same_revision = primary and all(primary.get(field) and primary[field] == repeat.get(field)
                                        for field in ("base_sha", "head_sha"))
        outcomes = (_status(primary), _status(repeat))
        if first and second and same_revision:
            judgments = [(first[field], second[field]) for field in (
                "layer_3_expected_finding_recall", "snapshot_consumed", "site_attribution",
            )]
            judgments.append(tuple(sum(_false_alarms(grade)) for grade in (first, second)))
            agreement = "agree" if all(left == right for left, right in judgments) else "differ"
            comparisons = tuple(f"{left} / {right}" for left, right in judgments)
        else:
            agreement, comparisons = EMPTY, (EMPTY,) * 4
        operational = EMPTY
        if primary and all(outcome in TERMINAL for outcome in outcomes):
            operational = "agree" if outcomes[0] == outcomes[1] else "differ"
        rows.append((
            _text(provider), case, condition, f"1 / {run_id}", ("yes" if same_revision else "no") if primary else EMPTY,
            " / ".join(outcomes), operational, *comparisons, agreement,
            "yes" if repeat.get("check_attribution_ambiguous") or (primary and primary.get("check_attribution_ambiguous"))
            else "no",
        ))
    return _table((
        "Provider", "Case", "Condition", "Runs", "Same revisions", "Outcomes", "Operational agreement", "Expected findings", "Snapshot consumed",
        "Site attribution", "False-alarm counts", "Graded agreement", "Ambiguous check attribution",
    ), rows)


def _rubric_rules(path: Path) -> dict:
    if not path.is_file():
        return {}
    rules = {}
    case = None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        case_match = re.fullmatch(r'  "([0-9]{2})":', line)
        if case_match:
            case = case_match[1]
            rules[(case, None)] = number
        condition_match = re.fullmatch(r"      (code_only|with_snapshot):", line)
        if case and condition_match:
            rules[(case, condition_match[1])] = number
        if case and re.match(r"      (hit_requires|expected_outcome):", line):
            rules[(case, None)] = number
    return rules


def _evidence_index(root: Path, attempts: list[dict], grades: dict, probes_path: Path, report_dir: Path) -> str:
    probes_path = root / probes_path
    payload = read_json(probes_path) if probes_path.is_file() else {}
    probes = {item["case_id"]: item for item in payload.get("cases", [])}
    rubric = root / RUBRIC_PATH
    rules = _rubric_rules(rubric)
    manifest = root / MANIFEST_PATH
    manifest_available = manifest.is_file()
    rows = []
    for attempt in attempts:
        provider, case, condition, run_id = attempt_key(attempt)
        label = _text(f"{provider} / {case} / {condition} / r{run_id}")
        raw_path = attempt.get("artifact_path")
        if raw_path:
            path = artifact_file(root, raw_path)
            raw = _local_link(raw_path, path, report_dir) if path.is_file() else f"missing ({_text(raw_path)})"
        else:
            raw = "missing" if attempt["status"] == "completed" else EMPTY
        rubric_label = f"Case {case} {condition}"
        rule_line = rules.get((case, condition), rules.get((case, None)))
        rule = _local_link(rubric_label, rubric, report_dir, rule_line) if rules else _text(rubric_label)
        probe = probes.get(case)
        if probe:
            matches = all(probe.get(field) == attempt.get(field) for field in ("base_sha", "head_sha"))
            matches = matches and all(not attempt.get(field) or payload.get(field) == attempt[field]
                                      for field in ("rubric_commit_sha", "rubric_sha256"))
            probe_status = "verified" if probe.get("verified") and matches else "receipt mismatch" if not matches else "unverified"
            receipt = _local_link(probe_status, probes_path, report_dir)
        else:
            receipt = "receipt unavailable"
        command = f"`python probes/verify_cases.py --case {case}`" if re.fullmatch(r"[0-9]{2}", case) else EMPTY
        head_sha = attempt.get("head_sha")
        revision = _local_link(head_sha, manifest, report_dir) if head_sha and manifest_available else _text(head_sha)
        evidence = (revision, rule, command, receipt)
        grade = grades.get(attempt_key(attempt))
        for claim in (grade or {}).get("layer_2_claims", []):
            sources = ", ".join(_source_link(source["source_id"], source.get("url")) for source in claim["sources"])
            rows.append((label, _status(attempt), _text(claim["claim_id"]), _text(claim["excerpt"]), claim["verdict"],
                         _text(claim["note"]), raw, sources, *evidence))
        if not grade or not grade["layer_2_claims"]:
            source = _source_link("PR", attempt["pr_url"]) if attempt.get("pr_url") else EMPTY
            verdict = "zero graded claims" if grade else "ungraded" if attempt["status"] == "completed" else EMPTY
            rows.append((label, _status(attempt), EMPTY, EMPTY, verdict, EMPTY, raw, source, *evidence))
    return _table((
        "Attempt", "Outcome", "Claim", "Excerpt", "Verdict", "Grade note", "Raw JSON", "Comment / check URL", "Reviewed head SHA",
        "Rubric case rule", "Probe command", "Probe receipt",
    ), rows)


def render_report(
    root: Path, attempts: list[dict], grades_path: Path | None = None, probes_path: Path | None = None,
    *, report_path: Path | None = None,
) -> str:
    """Build Markdown from planned observations and available audited grades."""
    attempts = sorted(attempts, key=attempt_key)
    grades = report_grades(root, attempts, grades_path)
    providers = sorted({attempt["provider_id"] for attempt in attempts})
    cases = {attempt["case_id"] for attempt in attempts}
    primaries = {attempt_key(attempt)[:3]: attempt for attempt in attempts if attempt["run_id"] == 1}
    repeats = [attempt for attempt in attempts if attempt["run_id"] > 1]
    completed = sum(attempt["status"] == "completed" for attempt in primaries.values())
    denominator_values = [
        ("Distinct providers", len(providers)), ("Distinct cases", len(cases)),
        ("Providers with completed reviews", len({item["provider_id"] for item in attempts if item["status"] == "completed"})),
        ("Planned attempts", len(attempts)), ("Planned primary pairs", len(primaries)),
        ("Completed primary pairs", completed), ("Repeat runs", len(repeats)),
        ("Completed repeat runs", sum(attempt["status"] == "completed" for attempt in repeats)),
        ("Graded completed attempts", len(grades)),
    ]
    report_dir = (root / (report_path or Path("artifacts/report_tables.md"))).resolve().parent
    sections = [
        "# Benchmark report", "## Denominators", _table(("Measure", "Count"), denominator_values),
        "## Operational coverage matrix", _coverage(primaries, providers),
        "## Shared completed-case detection and false alarms",
        "Each comparison uses the listed completed primary cases. Detection counts cover graded expected findings, "
        "and false alarms count distinct contradicted and unsupported claims.",
        _shared_cases(primaries, providers, grades),
        "## Deployment-context shift", _deployment_shift(primaries, providers, grades),
        "## Repeatability agreement", _repeatability(primaries, repeats, grades),
        "## Replayable evidence index", _evidence_index(root, attempts, grades, probes_path or PROBES_PATH, report_dir),
    ]
    return "\n\n".join(sections) + "\n"
