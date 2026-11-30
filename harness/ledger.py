"""Persistent attempt identities, transitions, and an auditable JSON export."""

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path


KEY_FIELDS = ("provider_id", "case_id", "condition", "run_id")
TERMINAL = frozenset({"completed", "quota_stop", "timeout", "error"})
TRANSITIONS = {
    "unattempted": {"branch_pushed", "timeout", "error"},
    "branch_pushed": {"pr_opened", "timeout", "error"},
    "pr_opened": {"polling", "timeout", "error"},
    "polling": TERMINAL,
    "timeout": {"branch_pushed"},
}
MUTABLE = {
    "status", "pr_number", "pr_url", "started_at", "deadline_at", "completed_at",
    "poll_count", "retry_count", "artifact_path", "terminal_signal_kind",
    "check_attribution_ambiguous", "last_error",
}
WHERE_KEY = "provider_id = ? AND case_id = ? AND condition = ? AND run_id = ?"

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    provider_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    condition TEXT NOT NULL,
    run_id INTEGER NOT NULL CHECK (run_id >= 1),
    is_repeat INTEGER NOT NULL CHECK (is_repeat IN (0, 1)),
    rubric_commit_sha TEXT NOT NULL,
    rubric_sha256 TEXT NOT NULL,
    repo_full_name TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    head_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    snapshot_supplied INTEGER NOT NULL CHECK (snapshot_supplied IN (0, 1)),
    evidence_sha256 TEXT,
    pr_body_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unattempted',
    pr_number INTEGER,
    pr_url TEXT,
    started_at TEXT,
    deadline_at TEXT,
    completed_at TEXT,
    poll_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    artifact_path TEXT,
    terminal_signal_kind TEXT,
    check_attribution_ambiguous INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    execution_index INTEGER NOT NULL,
    PRIMARY KEY (provider_id, case_id, condition, run_id)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    attempt_key TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_snapshots (
    attempt_key TEXT PRIMARY KEY,
    surfaces_json TEXT NOT NULL
);
"""


def attempt_key(row):
    return tuple(row[field] for field in KEY_FIELDS)


def write_json(path, payload):
    """Publish a complete UTF-8 JSON export even if the process is interrupted."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    scratch = Path(temporary.name)
    try:
        with temporary:
            temporary.write(body)
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def get(self, key):
        row = self.db.execute(f"SELECT * FROM attempts WHERE {WHERE_KEY}", key).fetchone()
        if row is None:
            raise ValueError(f"Attempt is not planned: {key}")
        return dict(row)

    def attempts(self):
        rows = self.db.execute(
            "SELECT * FROM attempts ORDER BY provider_id, condition, run_id, execution_index, case_id"
        )
        return [dict(row) for row in rows]

    def _event(self, key, at, event_type, detail):
        self.db.execute(
            "INSERT INTO events (attempt_key, timestamp, event_type, detail_json) VALUES (?, ?, ?, ?)",
            (json.dumps(key, separators=(",", ":")), at, event_type, json.dumps(detail, sort_keys=True)),
        )

    def seed(self, rows, execution_order, now):
        positions = {case: index for index, case in enumerate(execution_order)}
        with self.transaction():
            for planned in rows:
                row = {**planned, "execution_index": positions[planned["case_id"]]}
                key = attempt_key(row)
                existing = self.db.execute(f"SELECT * FROM attempts WHERE {WHERE_KEY}", key).fetchone()
                if existing is None:
                    values = {**row, "updated_at": now}
                    columns = ", ".join(values)
                    placeholders = ", ".join("?" for _ in values)
                    self.db.execute(f"INSERT INTO attempts ({columns}) VALUES ({placeholders})", tuple(values.values()))
                    self._event(key, now, "planned", {"status": "unattempted"})
                    continue
                changed = {field for field, value in row.items() if existing[field] != value}
                if changed == {"repo_full_name"} and existing["started_at"] is None and "<OWNER>" in existing["repo_full_name"]:
                    self.db.execute(
                        f"UPDATE attempts SET repo_full_name = ?, updated_at = ? WHERE {WHERE_KEY}",
                        (row["repo_full_name"], now, *key),
                    )
                    self._event(key, now, "sandbox_configured", {"repo_full_name": row["repo_full_name"]})
                elif changed:
                    raise ValueError(f"Plan differs from the pinned attempt {key}: {', '.join(sorted(changed))}")
        return self.attempts()

    def update(self, key, at, event_type, *, detail=None, expected=None, expected_artifact_path=None, **changes):
        if set(changes) - MUTABLE:
            raise ValueError("Attempt update contains an immutable field")
        with self.transaction():
            row = self.get(key)
            old = row["status"]
            if expected is not None and old not in expected:
                return row
            if expected_artifact_path is not None and row["artifact_path"] != expected_artifact_path:
                return row
            new = changes.get("status", old)
            if new != old and new not in TRANSITIONS.get(old, ()):
                raise ValueError(f"Invalid attempt transition {old} -> {new}")
            self._save(key, at, event_type, {"from": old, "to": new, **(detail or {})}, changes)
        return self.get(key)

    def start(self, key, at, deadline):
        with self.transaction():
            row = self.get(key)
            if row["started_at"] is None:
                changes = {"started_at": at, "deadline_at": deadline}
                self._save(key, at, "started", changes, changes)
        return self.get(key)

    def count(self, key, at, field, event_type, detail=None):
        if field not in {"poll_count", "retry_count"}:
            raise ValueError(f"Unknown attempt counter: {field}")
        with self.transaction():
            row = self.get(key)
            if row["status"] not in TERMINAL:
                self._save(key, at, event_type, detail or {}, {field: row[field] + 1})
        return self.get(key)

    def _save(self, key, at, event_type, detail, changes):
        values = {**changes, "updated_at": at}
        assignments = ", ".join(f"{name} = ?" for name in values)
        self.db.execute(f"UPDATE attempts SET {assignments} WHERE {WHERE_KEY}", (*values.values(), *key))
        self._event(key, at, event_type, detail)

    def checkpoint(self, key, surfaces, observed_at=None):
        ident = json.dumps(key, separators=(",", ":"))
        with self.transaction():
            if self.get(key)["status"] in TERMINAL:
                return
            self.db.execute(
                "INSERT INTO poll_snapshots VALUES (?, ?) "
                "ON CONFLICT(attempt_key) DO UPDATE SET surfaces_json = excluded.surfaces_json",
                (ident, json.dumps({"surfaces": surfaces, "observed_at": observed_at})),
            )

    def last_poll(self, key):
        ident = json.dumps(key, separators=(",", ":"))
        row = self.db.execute("SELECT surfaces_json FROM poll_snapshots WHERE attempt_key = ?", (ident,)).fetchone()
        if not row:
            return {}, None
        checkpoint = json.loads(row["surfaces_json"])
        return checkpoint["surfaces"], checkpoint["observed_at"]

    def export(self, path):
        with self.transaction():
            payload = {"attempts": self.attempts(), "events": [
                {**dict(row), "detail_json": json.loads(row["detail_json"])}
                for row in self.db.execute("SELECT * FROM events ORDER BY id")
            ]}
            write_json(path, payload)
        return payload
