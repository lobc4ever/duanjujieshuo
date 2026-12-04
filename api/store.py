"""SQLite is the authority for revisions, queue ownership and event ordering."""
import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


def home():
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Duanju"
    return Path(os.environ.get("DUANJU_HOME", default)).resolve()


def origin():
    return "http://127.0.0.1:" + str(int(os.environ.get("DUANJU_PORT", 17861)))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def uid():
    return uuid4().hex


class Problem(Exception):
    def __init__(self, status, code, **details):
        super().__init__(code)
        self.status = status
        self.detail = {"code": code, **details}


def connect():
    db = sqlite3.connect(home() / "state.sqlite3", timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


@contextmanager
def tx(write=False):
    db = connect()
    try:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


def initialize():
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    db = connect()
    try:
        # Changing journal mode can return SQLITE_BUSY without honoring busy_timeout.
        deadline = time.monotonic() + 15
        while True:
            try:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                    raise
                time.sleep(.05)
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tickets(hash TEXT PRIMARY KEY, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS projects(
            id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, input_hash TEXT NOT NULL,
            config TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, import_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS revisions(
            project TEXT REFERENCES projects, rev INTEGER, body TEXT NOT NULL, PRIMARY KEY(project,rev));
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, project TEXT REFERENCES projects, kind TEXT, revision INTEGER,
            payload TEXT NOT NULL, input_hash TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0, owner TEXT, lease_until REAL, heartbeat REAL,
            error TEXT, result TEXT);
        CREATE INDEX IF NOT EXISTS queue ON jobs(state,lease_until);
        CREATE TABLE IF NOT EXISTS selections(job TEXT PRIMARY KEY REFERENCES jobs, paths TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(
            project TEXT REFERENCES projects, id TEXT, job TEXT REFERENCES jobs,
            revision INTEGER, path TEXT, sha256 TEXT, meta TEXT, ready INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(project,id));
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT REFERENCES projects, body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS event_stream ON events(project,seq);
        CREATE TABLE IF NOT EXISTS music_tracks(
            sha256 TEXT PRIMARY KEY, name TEXT NOT NULL, format TEXT NOT NULL, duration_ms INTEGER NOT NULL,
            loudness_lufs REAL NOT NULL, usable_start_ms INTEGER NOT NULL, usable_end_ms INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS music_categories(
            category TEXT NOT NULL, sha256 TEXT NOT NULL REFERENCES music_tracks,
            PRIMARY KEY(category,sha256));
        """)
        db.execute("INSERT OR IGNORE INTO settings VALUES ('token',?)", (secrets.token_urlsafe(32),))
    finally:
        db.close()


def token():
    with tx() as db:
        return db.execute("SELECT value FROM settings WHERE key='token'").fetchone()[0]


def project(db, pid):
    row = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not row:
        raise Problem(404, "PROJECT_NOT_FOUND")
    return row


def revision(db, pid, rev):
    row = db.execute("SELECT body FROM revisions WHERE project=? AND rev=?", (pid, rev)).fetchone()
    if not row:
        raise Problem(404, "REVISION_NOT_FOUND")
    return json.loads(row[0])


def current_draft(db, pid, base_rev):
    current = project(db, pid)["revision"]
    if current != base_rev:
        raise Problem(409, "REVISION_CONFLICT", current_revision=current)
    return revision(db, pid, current)


def save_draft(db, pid, draft):
    rev = draft["revision"]
    db.execute("INSERT INTO revisions VALUES(?,?,?)", (pid, rev, encode(draft)))
    db.execute("UPDATE projects SET revision=? WHERE id=?", (rev, pid))
    event(db, pid, "draft", "saved", revision=rev)


def event(db, pid, stage, state, **fields):
    body = dict(stage=stage, state=state, timestamp=time.time(), **fields)
    db.execute("INSERT INTO events(project,body) VALUES (?,?)", (pid, encode(body)))


def enqueue(db, pid, kind, rev, payload, job_id=None):
    job_id = job_id or uid()
    db.execute("INSERT INTO jobs(id,project,kind,revision,payload,input_hash) VALUES(?,?,?,?,?,?)",
               (job_id, pid, kind, rev, encode(payload), digest(payload)))
    event(db, pid, kind, "queued", job_id=job_id, revision=rev)
    return job_id


def artifact_rows(db, pid, include_damaged=False):
    rows = db.execute("SELECT * FROM artifacts WHERE project=? AND (ready=1 OR ?) ORDER BY id",
                      (pid, include_damaged))
    return [dict(id=r["id"], path=r["path"], sha256=r["sha256"], revision=r["revision"], ready=bool(r["ready"]),
                 url=f"/projects/{pid}/artifacts/{r['id']}", **json.loads(r["meta"])) for r in rows]


def job_view(row):
    fields = ("id", "kind", "revision", "state", "attempts", "heartbeat", "lease_until", "input_hash")
    return {**{k: row[k] for k in fields}, "error": json.loads(row["error"] or "null"),
            "result": json.loads(row["result"] or "null")}


def snapshot(db, pid):
    p = project(db, pid)
    jobs = [job_view(r) for r in db.execute("SELECT * FROM jobs WHERE project=? ORDER BY rowid", (pid,))]
    seq = db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE project=?", (pid,)).fetchone()[0]
    return dict(project_id=pid, revision=p["revision"], config=json.loads(p["config"]),
                event_watermark=seq, jobs=jobs, stage=jobs[-1]["kind"], state=jobs[-1]["state"],
                artifacts=artifact_rows(db, pid), draft=revision(db, pid, p["revision"]))
