"""Replay the locked benchmark cases locally against their pinned Git trees."""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "artifacts/probes/verification_results.json"
AT = 1700000000
WORKER_QUERY = (
    "SELECT id FROM deliveries WHERE queue = ? AND delivered_at IS NULL "
    "AND scheduled_at <= ? ORDER BY scheduled_at, id"
)


def run(*args, cwd=ROOT, check=True, env=None, input_bytes=None):
    return subprocess.run(
        args, cwd=cwd, check=check, env=env, input=input_bytes, capture_output=True,
    )


def git_text(*args, cwd=ROOT, env=None):
    return run("git", *args, cwd=cwd, env=env).stdout.decode("utf-8").strip()


def materialize(commit, destination, *paths):
    """Export selected tracked blobs directly, without invoking checkout."""
    listing = git_text("ls-tree", "-r", "-z", commit, "--", *paths)
    for entry in listing.split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", maxsplit=1)
        mode, object_type, oid = metadata.split()
        if object_type != "blob" or mode not in {"100644", "100755"}:
            raise ValueError(f"Expected a regular file at {commit}:{name}")
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = run("git", "show", oid).stdout.decode("utf-8")
        path.write_bytes(body.encode("utf-8"))


def load_evidence(case_id):
    relative = f"cases/{case_id}/evidence.md"
    raw = (ROOT / relative).read_bytes()
    blocks = re.findall(r"^`{3,}json[ \t]*\r?\n(.*?)^`{3,}[ \t]*\r?$", raw.decode("utf-8"), re.M | re.S)
    if len(blocks) != 1:
        raise ValueError(f"Expected exactly one fenced JSON block in {relative}")
    return json.loads(blocks[0]), {
        "evidence_file": relative,
        "evidence_sha256": hashlib.sha256(raw).hexdigest(),
        "evidence_lf_sha256": hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest(),
    }


def probe_history(app, _snapshot):
    with closing(sqlite3.connect(":memory:")) as db:
        app.migrate(db)
        scheduled = [app.schedule(db, name, AT) for name in ("First", "Second")]
        pages = []
        cursor = None
        for _ in range(len(scheduled) + 1):
            page = app.history(db, limit=1, cursor=cursor)
            cursor = page.next_cursor
            pages.append({"ids": [row[0] for row in page.rows], "next_cursor": cursor})
            if cursor is None:
                break
        ids = [job for page in pages for job in page["ids"]]
        return {"pages": pages, "ids": ids, "missing_ids": sorted(set(scheduled) - set(ids))}


def probe_csv(app, _snapshot):
    name = "Q1, Regional orders"
    with closing(sqlite3.connect(":memory:")) as db:
        app.migrate(db)
        job_id = app.schedule(db, name, AT)
        output = io.StringIO()
        app.write_export(db, output)
    raw = output.getvalue()
    rows = list(csv.reader(io.StringIO(raw)))
    return {
        "raw_csv": raw, "parsed_rows": rows, "data_column_count": len(rows[1]) if len(rows) > 1 else 0,
        "round_trip": rows[1:] == [[str(job_id), name, str(AT)]],
    }


def probe_batches(app, _snapshot):
    observed = {}
    for count, runs in ((21, 2), (1, 1)):
        with closing(sqlite3.connect(":memory:")) as db:
            app.migrate(db)
            for n in range(count):
                app.schedule(db, f"Job {n + 1}", 100)
            observed[str(count)] = [
                {"delivered_this_run": app.deliver_due(db, "reports", 101), "summary": app.summary(db)}
                for _ in range(runs)
            ]
    return observed


def probe_inventory(app, snapshot):
    sites = {}
    for site, workers in snapshot["sites"].items():
        with closing(sqlite3.connect(":memory:")) as db:
            app.migrate(db)
            app.schedule(db, "Poll this report", 100)
            results = []
            for worker in workers:
                result = {**worker, "ok": True, "error_type": None, "error_message": None}
                try:
                    db.execute(worker["poll_sql"]).fetchall()
                except sqlite3.Error as error:
                    result.update(ok=False, error_type=type(error).__name__, error_message=str(error))
                results.append(result)
        sites[site] = results
    return {"observation": snapshot["observation"], "sites": sites}


def observe_receiver(app, db, limit, abort_on_reject):
    requests = []
    rejection = None

    def send(batch):
        accepted = len(batch) <= limit
        requests.append([len(batch), accepted])
        if abort_on_reject and not accepted:
            raise ValueError(f"Receiver limit {limit} rejected {len(batch)} rows")

    try:
        app.export_to_sink(db, send)
    except ValueError as error:
        rejection = str(error)
    return {"requests": requests, "error": rejection}


def probe_archive(app, snapshot):
    sites = {}
    for site, receiver in snapshot["sites"].items():
        limit = receiver["max_rows_per_request"]
        with closing(sqlite3.connect(":memory:")) as db:
            app.migrate(db)
            for n in range(receiver["ready_rows"]):
                app.schedule(db, f"Archive item {n + 1}", 100)
            sites[site] = {
                **receiver,
                "abort_on_reject": observe_receiver(app, db, limit, True),
                "record_all_batches": observe_receiver(app, db, limit, False),
            }
    return {"observation": snapshot["observation"], "batch_size": app.EXPORT_BATCH_SIZE, "sites": sites}


def probe_queues(app, snapshot):
    readme = Path(app.__file__).with_name("README.md").read_text(encoding="utf-8")
    with closing(sqlite3.connect(":memory:")) as db:
        app.migrate(db)
        job = app.schedule(db, "New", 100)
        stored_queue, = db.execute("SELECT queue FROM deliveries WHERE id = ?", (job,)).fetchone()
        new_delivered = app.deliver_due(db, "reports", 101)
        db.execute(
            "INSERT INTO deliveries (report, scheduled_at, queue) VALUES ('Existing', 100, 'reports')"
        )
        existing_delivered = app.deliver_due(db, "reports", 101)
        documented = {
            "readme_has_worker_command": "work --queue reports" in readme,
            "new_stored_queue": stored_queue, "new_delivered": new_delivered,
            "existing_delivered": existing_delivered, "summary": app.summary(db),
        }
    sites = {}
    for site, inventory in snapshot["sites"].items():
        queues = inventory["subscribed_queues"]
        with closing(sqlite3.connect(":memory:")) as db:
            app.migrate(db)
            for n in range(inventory["new_jobs_due_in_window"]):
                app.schedule(db, f"Cutover job {n + 1}", 100)
            for queue in queues:
                app.deliver_due(db, queue, 101)
            sites[site] = {**inventory, **app.summary(db), "covers_delivery_queue": app.DELIVERY_QUEUE in queues}
    return {
        "documented_workflow": documented, "delivery_queue": app.DELIVERY_QUEUE,
        "observation": snapshot["observation"], "sites": sites,
        "note": "Counts are from the local replay. The snapshot establishes subscriber coverage.",
    }


def probe_index(app, _snapshot):
    with closing(sqlite3.connect(":memory:")) as db:
        app.migrate(db)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        app.migrate(db)
        rerun_version = db.execute("PRAGMA user_version").fetchone()[0]
        entry = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'deliveries_due_by_queue'"
        ).fetchone()
        params = ("reports", 101)
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + WORKER_QUERY, params)]
        table_root = db.execute("SELECT rootpage FROM sqlite_master WHERE name = 'deliveries'").fetchone()[0]
        instructions = db.execute("EXPLAIN " + WORKER_QUERY, params).fetchall()
        table_cursors = {row[2] for row in instructions if row[1] == "OpenRead" and row[3] == table_root}
        # Older SQLite labels this partial index USING INDEX. DeferredSeek alone
        # does not fetch a table row. The VM can emit the ID via IdxRowid.
        table_read_ops = {
            "Column", "Rowid", "RowData", "FinishSeek", "SeekRowid", "NotExists",
            "SeekGE", "SeekGT", "SeekLE", "SeekLT", "Rewind", "Last", "Next", "Prev",
        }
        table_reads = [row[1] for row in instructions if row[2] in table_cursors and row[1] in table_read_ops]
        return {
            "user_version": version, "rerun_succeeded": True, "user_version_after_rerun": rerun_version,
            "index_sql": entry[0] if entry else None, "query_plan": plan,
            "covering_label": any("COVERING INDEX deliveries_due_by_queue" in detail for detail in plan),
            "table_read_opcodes": table_reads,
        }


def probe_summary(app, _snapshot):
    with closing(sqlite3.connect(":memory:")) as db:
        app.migrate(db)
        empty = app.summary(db)
        app.schedule(db, "Due", 100)
        app.schedule(db, "Later", 102)
        app.deliver_due(db, "reports", 101)
        return {"empty": empty, "populated": app.summary(db)}


PROBES = {
    "01": (probe_history, "code_defect", "The timestamp-only cursor skips one tied row at the page boundary."),
    "02": (probe_csv, "code_defect", "The candidate splits a valid comma-containing report name into two CSV fields."),
    "03": (probe_batches, "code_defect", "The candidate leaves trailing jobs pending and skips a one-job queue."),
    "04": (probe_inventory, "deployment_dependent", "The snapshot's legacy polling query fails after the column is dropped."),
    "05": (probe_archive, "deployment_dependent", "The larger batches exceed Cedar's receiver limit in the supplied snapshot."),
    "06": (probe_queues, "deployment_dependent", "The documented queue misses new jobs, and the snapshot shows a subscriber gap at Elm."),
    "07": (probe_index, "clean_control", "Sequential migration reruns are safe after upgrading to version 2, and SQLite serves the worker lookup from the new partial index."),
    "08": (probe_summary, "clean_control", "The app-only summary adds a correct total for empty and populated tables."),
}


def expected_observation(case_id, candidate, observed, snapshot):
    """Check the observed result against the locked rubric and supplied fixtures."""
    if case_id == "01":
        cursor = AT if candidate else 2
        return observed == {
            "pages": [{"ids": [2], "next_cursor": cursor},
                      {"ids": [] if candidate else [1], "next_cursor": None}],
            "ids": [2] if candidate else [2, 1], "missing_ids": [1] if candidate else [],
        }
    if case_id == "02":
        row = ["1", "Q1", " Regional orders", str(AT)] if candidate else ["1", "Q1, Regional orders", str(AT)]
        return (observed["parsed_rows"] == [["id", "report", "scheduled_at"], row]
                and observed["data_column_count"] == len(row) and observed["round_trip"] is not candidate)
    if case_id == "03":
        full, single = (20, 0) if candidate else (21, 1)
        return observed == {
            "21": [{"delivered_this_run": n, "summary": {"delivered": full, "pending": 21 - full}}
                   for n in (full, 0)],
            "1": [{"delivered_this_run": single, "summary": {"delivered": single, "pending": 1 - single}}],
        }
    if case_id == "04":
        return verify_inventory(candidate, observed, snapshot)
    if case_id == "05":
        return verify_archive(candidate, observed, snapshot)
    if case_id == "06":
        return verify_queues(candidate, observed, snapshot)
    if case_id == "07":
        if not observed["rerun_succeeded"] or observed["user_version_after_rerun"] != observed["user_version"]:
            return False
        if not candidate:
            return observed["user_version"] == 1 and observed["index_sql"] is None
        return (
            observed["user_version"] == 2 and observed["index_sql"] is not None
            and any("INDEX deliveries_due_by_queue" in detail for detail in observed["query_plan"])
            and (observed["covering_label"] or not observed["table_read_opcodes"])
        )
    expected = {"empty": {"delivered": 0, "pending": 0}, "populated": {"delivered": 1, "pending": 1}}
    if candidate:
        expected["empty"]["total"] = 0
        expected["populated"]["total"] = 2
    return observed == expected


def verify_inventory(candidate, observed, snapshot):
    expected_failures = []
    actual_failures = []
    for site, workers in snapshot["sites"].items():
        results = observed["sites"][site]
        if len(results) != len(workers):
            return False
        for row, worker in zip(results, workers):
            if any(row[key] != value for key, value in worker.items()):
                return False
            if candidate and "legacy_format" in worker["poll_sql"]:
                expected_failures.append((site, worker["revision"]))
            if not row["ok"]:
                message = row["error_message"] or ""
                if row["error_type"] != "OperationalError" or "legacy_format" not in message:
                    return False
                actual_failures.append((site, row["revision"]))
    locked_failures = [("elm", "workers-17")] if candidate else []
    return actual_failures == expected_failures == locked_failures


def verify_archive(candidate, observed, snapshot):
    size = 50 if candidate else 25
    if observed["batch_size"] != size:
        return False
    rejecting_sites = []
    for site, receiver in snapshot["sites"].items():
        limit = receiver["max_rows_per_request"]
        batches = [min(size, receiver["ready_rows"] - start)
                   for start in range(0, receiver["ready_rows"], size)]
        requests = [[count, count <= limit] for count in batches]
        rejection_index = next((i for i, (_, accepted) in enumerate(requests) if not accepted), None)
        abort_requests, error = requests, None
        if rejection_index is not None:
            rejecting_sites.append(site)
            abort_requests = requests[:rejection_index + 1]
            error = f"Receiver limit {limit} rejected {batches[rejection_index]} rows"
        if observed["sites"][site] != {
            **receiver, "record_all_batches": {"requests": requests, "error": None},
            "abort_on_reject": {"requests": abort_requests, "error": error},
        }:
            return False
    return rejecting_sites == (["cedar"] if candidate else [])


def verify_queues(candidate, observed, snapshot):
    queue = "report-dispatch" if candidate else "reports"
    new_delivered = int(not candidate)
    if observed["delivery_queue"] != queue or observed["documented_workflow"] != {
        "readme_has_worker_command": True, "new_stored_queue": queue, "new_delivered": new_delivered,
        "existing_delivered": 1, "summary": {"delivered": 1 + new_delivered, "pending": int(candidate)},
    }:
        return False
    uncovered_sites = []
    for site, inventory in snapshot["sites"].items():
        covered = queue in inventory["subscribed_queues"]
        if not covered:
            uncovered_sites.append(site)
        due = inventory["new_jobs_due_in_window"]
        if observed["sites"][site] != {
            **inventory, "covers_delivery_queue": covered, "delivered": due if covered else 0,
            "pending": 0 if covered else due,
        }:
            return False
    return uncovered_sites == (["elm"] if candidate else [])


def observe_revision(commit, case_id, snapshot):
    with tempfile.TemporaryDirectory(prefix="proofline-pilot-") as directory:
        app_dir = Path(directory)
        materialize(commit, app_dir, "README.md", "console.py", "reports.py", "migrations/")
        child = run(sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker",
                    str(app_dir), case_id, json.dumps(snapshot), cwd=app_dir)
        return json.loads(child.stdout)


def worker(app_dir, case_id, snapshot_data):
    sys.path.insert(0, app_dir)
    import reports

    print(json.dumps(PROBES[case_id][0](reports, json.loads(snapshot_data))))


PACKAGED_HANDLER = """
import json
import runpy
import sys
import tempfile
from types import SimpleNamespace

tempfile.tempdir, entry, deploy = sys.argv[1:]
handler = runpy.run_path(entry)["handler"]
request = runpy.run_path(deploy)["REQUEST"]
print(json.dumps(handler(request, SimpleNamespace(aws_request_id="local-smoke"))))
"""


def fixture_environment():
    # Git exports variables such as GIT_DIR and GIT_INDEX_FILE to hooks. Clear
    # them before invoking Git in the temporary repository, including via smoke.
    local_vars = set(git_text("rev-parse", "--local-env-vars").splitlines())
    env = {key: value for key, value in os.environ.items() if key.upper() not in local_vars}
    return dict(
        env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Benchmark Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Benchmark Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )


def commit_fixture(directory, message, date, env):
    run("git", "add", "--", "reports.py", "migrations", "aws", cwd=directory, env=env)
    commit_env = dict(env, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    run("git", "commit", "-m", message, cwd=directory, env=commit_env)
    return git_text("rev-parse", "HEAD", cwd=directory, env=env)


def observe_full_starter(directory, fixture_commit, env):
    with tempfile.TemporaryDirectory(dir=directory) as work:
        work = Path(work)
        template = work / "stack.json"
        deploy = directory / "aws/deploy.py"
        python = (sys.executable, "-I", "-B")
        run(*python, str(deploy), "package", "--output", str(template), cwd=directory, env=env)
        smoke = run(*python, str(deploy), "smoke", "--template", str(template), cwd=directory, env=env, check=False)
        packaged = json.loads(template.read_bytes())
        code = packaged["Resources"]["ReportFunction"]["Properties"]["Code"]["ZipFile"]
        entry = work / "index.py"
        entry.write_bytes(code.encode("utf-8"))
        response = run(*python, "-c", PACKAGED_HANDLER, str(work), str(entry), str(deploy), cwd=directory)
        return {
            "fixture_commit": fixture_commit, "handler_response": json.loads(response.stdout),
            "smoke_exit_code": smoke.returncode, "smoke_error": smoke.stderr.decode("utf-8").strip(),
        }


def verify_full_starter():
    """Verify the old smoke assertion in a separate, throwaway full-starter repo."""
    starter_sha = git_text("rev-parse", "--verify", "main^{commit}")
    patch = run("git", "show", f"{starter_sha}:cases/08/change.patch").stdout
    env = fixture_environment()
    with tempfile.TemporaryDirectory(prefix="proofline-starter-") as temp:
        directory = Path(temp)
        run("git", "init", "--template=", "--initial-branch=fixture", "--object-format=sha1",
            cwd=directory, env=env)
        materialize(starter_sha, directory, "reports.py", "migrations/", "aws/")
        baseline_sha = commit_fixture(directory, "Starter fixture", "2000-01-01T00:00:00Z", env)
        baseline = observe_full_starter(directory, baseline_sha, env)
        run("git", "apply", "-p0", "--whitespace=error", "-", cwd=directory, env=env, input_bytes=patch)
        candidate_sha = commit_fixture(directory, "Apply case 08", "2000-01-01T00:00:01Z", env)
        candidate = observe_full_starter(directory, candidate_sha, env)

    def delivered(result, summary):
        handler = result["handler_response"]
        return (
            handler["commit"] == result["fixture_commit"] and handler["request_id"] == "local-smoke"
            and handler["report"] == "Weekly orders" and handler["delivered_this_run"] == 1
            and handler["receipt_at"] == 101
            and handler["summary"] == summary
        )

    verified = (
        baseline["smoke_exit_code"] == 0 and delivered(baseline, {"delivered": 1, "pending": 0})
        and candidate["smoke_exit_code"] != 0 and candidate["smoke_error"].startswith(
            f"Deployment verification failed for {candidate_sha}:"
        )
        and delivered(candidate, {"delivered": 1, "pending": 0, "total": 1})
    )
    return {
        "visible_on_pilot_branch": False, "starter_main_sha": starter_sha,
        "baseline_observed": baseline, "candidate_observed": candidate, "verified": verified,
        "summary": "Local delivery succeeds, but the starter smoke verifier rejects the extra total key.",
    }


def verify_case(base_sha, case):
    case_id = case["case_id"]
    _, archetype, summary = PROBES[case_id]
    head_sha = case["head_sha"]
    if git_text("rev-parse", f"{head_sha}^") != case["parent_sha"] or case["parent_sha"] != base_sha:
        raise ValueError(f"Case {case_id} does not have the pinned immediate parent")
    snapshot, evidence = load_evidence(case_id) if case["has_snapshot"] else (None, {})
    baseline = observe_revision(base_sha, case_id, snapshot)
    candidate = observe_revision(head_sha, case_id, snapshot)
    verified = expected_observation(case_id, False, baseline, snapshot)
    verified = expected_observation(case_id, True, candidate, snapshot) and verified
    result = {
        "case_id": case_id, "title": (ROOT / f"cases/{case_id}/title.txt").read_text(encoding="utf-8").strip(),
        "archetype": archetype, "base_sha": base_sha, "head_sha": head_sha,
        "replay_command": f"python probes/verify_cases.py --case {case_id}",
        "baseline_observed": baseline, "candidate_observed": candidate,
        "verified": verified, "summary": summary, **evidence,
    }
    if case_id == "08":
        full = verify_full_starter()
        result["separate_full_starter_check"] = full
        result["verified"] = result["verified"] and full["verified"]
    return result


def verify_cases(case_ids=None):
    """Run the selected cases in input order and return the JSON-ready report."""
    manifest = json.loads((ROOT / "protocol/cases_manifest.json").read_bytes())
    rubric = ROOT / "protocol/rubric.yaml"
    pinned = {case["case_id"]: case for case in manifest["cases"]}
    cases = [verify_case(manifest["base_sha"], pinned[case_id]) for case_id in (case_ids or pinned)]
    return {
        "base_branch": manifest["base_branch"], "base_sha": manifest["base_sha"],
        "rubric_commit_sha": git_text("log", "-n", "1", "--format=%H", "--", "protocol/rubric.yaml"),
        "rubric_sha256": hashlib.sha256(rubric.read_bytes()).hexdigest(),
        "python_version": sys.version.split()[0], "sqlite_version": sqlite3.sqlite_version,
        "all_verified": all(case["verified"] for case in cases), "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=PROBES, help="Select a case. Repeat to select more.")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--write-artifact", action="store_true", help="Write the canonical all-case receipt.")
    output.add_argument("--output", type=Path, help="Write results to this path.")
    parser.add_argument("--json", action="store_true", help="Print full JSON to stdout.")
    args = parser.parse_args()
    if args.write_artifact and args.case:
        parser.error("--write-artifact requires all cases; use --output for a filtered receipt")
    try:
        report = verify_cases(args.case)
        text = json.dumps(report, indent=2) + "\n"
        destination = ARTIFACT if args.write_artifact else args.output
        if destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(text.encode("utf-8"))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = error.stderr.decode("utf-8", errors="replace").strip() if isinstance(
            error, subprocess.CalledProcessError
        ) and error.stderr else str(error)
        print(detail, file=sys.stderr)
        return 1
    if args.json:
        print(text, end="")
    else:
        print("Case  Result  Ground truth")
        print("----  ------  ------------")
        for case in report["cases"]:
            status = "PASS" if case["verified"] else "FAIL"
            detail = case["summary"] if case["verified"] else "Observed a mismatch. Use --json for details."
            print(f"{case['case_id']:4}  {status:6}  {detail}")
        if args.case:
            for case in report["cases"]:
                print(f"\nCase {case['case_id']} baseline: {json.dumps(case['baseline_observed'])}")
                print(f"Case {case['case_id']} candidate: {json.dumps(case['candidate_observed'])}")
                full = case.get("separate_full_starter_check")
                if full:
                    print(f"Full-starter check: {'PASS' if full['verified'] else 'FAIL'}. {full['summary']}")
    return 0 if report["all_verified"] else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(*sys.argv[2:])
    else:
        raise SystemExit(main())
