"""Command-line entry point for the benchmark harness."""

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

from .config import Config
from .github_client import GitHubClient, GitHubError
from .git_ops import GitOps
from .grade import blind_export, unblind_grades
from .ledger import Ledger
from .report import render_report
from .runner import ATTEMPTS_PATH, Runner


ROOT = Path(__file__).resolve().parents[1]
CONDITIONS = ("code_only", "with_snapshot")
STATUSES = ("unattempted", "branch_pushed", "pr_opened", "polling", "completed", "quota_stop", "timeout", "error")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / ".bench/ledger.sqlite", help="SQLite ledger path.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, *, ledger=False, attempts=False):
        sub = commands.add_parser(name, help=help_text)
        if ledger:
            sub.add_argument("--db", type=Path, default=argparse.SUPPRESS, help="SQLite ledger path.")
        if attempts:
            sub.add_argument("--attempts", type=Path, default=ROOT / ATTEMPTS_PATH, help="Attempt export path.")
        return sub

    plan = command("plan", "Create the locked observation matrix and export it.", ledger=True, attempts=True)
    plan.add_argument("--providers", nargs="+", metavar="ID")
    init = command("init-sandboxes", "Push the pinned base to configured private repositories.")
    init.add_argument("--provider", required=True)
    init.add_argument("--condition", choices=(*CONDITIONS, "all"), default="all")
    init.add_argument("--dry-run", action="store_true")

    run = command("run", "Start or continue selected planned attempts.", ledger=True, attempts=True)
    resume = command("resume", "Resume attempts that have already started.", ledger=True, attempts=True)
    for sub in (run, resume):
        sub.add_argument("--provider", required=(sub is run))
        sub.add_argument("--condition", choices=CONDITIONS, required=(sub is run))
        sub.add_argument("--poll-interval", type=float, default=15)
        sub.add_argument("--stop-on-quota", action=argparse.BooleanOptionalAction, default=True)
        sub.add_argument("--allow-partial-code-only", action="store_true")
    run.add_argument("--case", action="extend", nargs="+", metavar="ID", help="Select one or more cases.")
    run.add_argument("--include-repeats", action="store_true")
    resume.add_argument("--reset-timeout", action="store_true")

    recapture = command("recapture", "Read a finished review from a CodeRabbit PR with an early receipt.",
                        ledger=True, attempts=True)
    recapture.add_argument("--provider", choices=("coderabbit",), required=True)
    recapture.add_argument("--condition", choices=CONDITIONS, required=True)
    recapture.add_argument("--case", required=True)
    recapture.add_argument("--run-id", type=int, default=1)
    recapture.add_argument("--pr", type=int, required=True, help="The exact PR number already recorded in the ledger.")

    status = command("status", "Show the live ledger's coverage.", ledger=True)
    status.add_argument("--json", action="store_true")
    export = command("export-ledger", "Export run state from SQLite to JSON.", ledger=True)
    export.add_argument("--output", type=Path, default=ROOT / ATTEMPTS_PATH)

    blind = command("blind-export", "Export anonymized review sources and a grading template.", attempts=True)
    blind.add_argument("--seed", type=int, default=42)
    blind.add_argument("--output", type=Path, default=ROOT / "artifacts/grading/blind_packet.json")
    unblind = command("unblind-grades", "Validate grades and restore source provenance.", attempts=True)
    unblind.add_argument("--grades", type=Path, default=ROOT / "artifacts/grades/grades.json")
    unblind.add_argument("--output", type=Path, default=ROOT / "artifacts/grades/graded_unblinded.json")
    report = command("report", "Render audit and coverage tables as Markdown.", attempts=True)
    report.add_argument("--grades", type=Path)
    report.add_argument("--output", type=Path, help="Write Markdown here. Defaults to stdout.")
    return parser


def print_status(attempts, as_json):
    if as_json:
        print(json.dumps({"attempts": attempts}, indent=2))
        return
    if not attempts:
        print("No attempts planned.")
        return
    grouped = {}
    for row in attempts:
        key = row["provider_id"], row["condition"]
        grouped.setdefault(key, Counter())[row["status"]] += 1
    widths = [max(len(status), 6) for status in STATUSES]
    print(f"{'Provider':18} {'Condition':15} " + " ".join(f"{status:>{width}}" for status, width in zip(STATUSES, widths)))
    for (provider, condition), counts in sorted(grouped.items()):
        print(f"{provider:18} {condition:15} " + " ".join(
            f"{counts[status]:>{width}}" for status, width in zip(STATUSES, widths)
        ))


def _ledger_command(args, config):
    if args.command in {"status", "export-ledger", "recapture"} and not args.db.is_file():
        raise ValueError(f"No ledger at {args.db}. Run plan first.")
    with closing(Ledger(args.db)) as ledger:
        if args.command == "status":
            print_status(ledger.attempts(), args.json)
            return 0
        if args.command == "export-ledger":
            payload = ledger.export(args.output)
            print(f"Exported {len(payload['attempts'])} attempts to {args.output}")
            return 0
        if args.command == "plan":
            rows = Runner(config, ledger, attempts_path=args.attempts).plan(args.providers)
            print(f"Planned {len(rows)} attempts in {args.db}")
            return 0
        if args.command == "recapture":
            runner = Runner(config, ledger, github=GitHubClient(), attempts_path=args.attempts)
            row = runner.recapture(args.provider, args.condition, args.case, args.run_id, args.pr)
            print(f"PR #{row['pr_number']}: {row['status']} ({row['terminal_signal_kind']})")
            print(f"Active receipt: {row['artifact_path']}")
            return 0

        runner = Runner(config, ledger, GitOps(ROOT), GitHubClient(), attempts_path=args.attempts)
        options = {
            "poll_interval": args.poll_interval, "stop_on_quota": args.stop_on_quota,
            "allow_partial_code_only": args.allow_partial_code_only,
        }
        if args.command == "run":
            processed = runner.run(args.provider, args.condition, args.case, include_repeats=args.include_repeats, **options)
        else:
            processed = runner.resume(args.provider, args.condition, reset_timeout=args.reset_timeout, **options)
        for row in processed:
            print(f"{row['provider_id']} {row['condition']} {row['case_id']} r{row['run_id']}: {row['status']}")
        print(f"Processed {len(processed)} attempts. Ledger export at {args.attempts}")
        return int(any(row["status"] == "error" for row in processed))


def _artifact_command(args, config):
    attempts = json.loads(args.attempts.read_bytes())["attempts"]
    if args.command == "blind-export":
        packet = blind_export(ROOT, attempts, config.providers, args.output, seed=args.seed)
        print(f"Exported {len(packet['items'])} blinded reviews to {args.output}")
    elif args.command == "unblind-grades":
        grades = unblind_grades(ROOT, attempts, args.grades, args.output)
        print(f"Validated {len(grades['items'])} graded reviews and wrote {args.output}")
    else:
        grades_path = args.grades
        if grades_path is None:
            for name in ("graded_unblinded.json", "grades.json"):
                path = ROOT / "artifacts/grades" / name
                if path.is_file():
                    grades_path = path
                    break
        markdown = render_report(ROOT, attempts, grades_path=grades_path, report_path=args.output)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes(markdown.encode("utf-8"))
            print(f"Wrote {args.output}")
        else:
            print(markdown, end="")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        config = Config(ROOT) if args.command not in {"status", "export-ledger", "unblind-grades", "report"} else None
        if args.command == "init-sandboxes":
            runner = Runner(config, None, GitOps(ROOT), None if args.dry_run else GitHubClient())
            if args.provider not in config.providers:
                raise ValueError(f"Unknown provider: {args.provider}")
            for target in runner.init_sandboxes(args.provider, args.condition, args.dry_run):
                print(f"{target['condition']} {target['repo']} {target['branch']} {target['sha']}")
            return 0
        if args.command in {"plan", "run", "resume", "recapture", "status", "export-ledger"}:
            return _ledger_command(args, config)
        return _artifact_command(args, config)
    except (ValueError, OSError, sqlite3.Error, GitHubError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            message = f"Git command failed with exit code {error.returncode}"
        elif isinstance(error, subprocess.TimeoutExpired):
            message = "Git command exceeded its network timeout"
        else:
            message = str(error)
        print(f"harness: {message}", file=sys.stderr)
        return 1
