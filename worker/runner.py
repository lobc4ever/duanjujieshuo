"""One worker per service. Lease tokens fence every write after a reclaim."""
import json
import logging
import os
import sys
import threading
import time
from importlib.metadata import entry_points
from pathlib import Path

from api.store import (Problem, artifact_rows, encode, event, home, tx, uid)
from worker import PREVIEW_JOBS
from worker.media import candidates, import_local, import_outro, sha

LEASE_SECONDS = 20


def handlers():
    return {ep.name: ep for ep in entry_points(group="duanju.jobs.v1")}


class LostLease(Exception):
    pass


class Context:
    def __init__(self, row, owner):
        self.job_id, self.project_id = row["id"], row["project"]
        self.revision, self.kind, self.owner = row["revision"], row["kind"], owner
        self.root = home() / "projects" / self.project_id
        self.lost = threading.Event()

    def check(self):
        if self.lost.is_set():
            raise LostLease()

    def guard(self, db):
        row = db.execute("SELECT owner,state,lease_until FROM jobs WHERE id=?", (self.job_id,)).fetchone()
        if row["owner"] != self.owner or row["state"] != "running" or row["lease_until"] <= time.time():
            raise LostLease()

    def artifacts(self):
        with tx() as db:
            return {a["id"]: a for a in artifact_rows(db, self.project_id, include_damaged=True)}

    def selection(self, source):
        with tx(True) as db:
            self.guard(db)
            row = db.execute("SELECT paths FROM selections WHERE job=?", (self.job_id,)).fetchone()
            if row:
                return [Path(p) for p in json.loads(row["paths"])]
            paths = candidates(source)
            db.execute("INSERT INTO selections VALUES(?,?)", (self.job_id, encode(list(map(str, paths)))))
            return paths

    def valid(self, artifact):
        path = self.root / artifact["path"]
        return path.is_file() and sha(path) == artifact["sha256"]

    def publish(self, artifact_id, path, checksum, meta, completed, total, unit="episodes"):
        with tx(True) as db:
            self.guard(db)
            self.record(db, artifact_id, path, checksum, meta, completed, total, unit)

    def record(self, db, artifact_id, path, checksum, meta, completed, total, unit):
        relative = path.resolve().relative_to(self.root.resolve()).as_posix()
        current = db.execute("SELECT job FROM artifacts WHERE project=? AND id=?",
                             (self.project_id, artifact_id)).fetchone()
        if current and current["job"] != self.job_id:
            raise Problem(409, "ARTIFACT_ID_CONFLICT", artifact_id=artifact_id)
        db.execute("INSERT OR REPLACE INTO artifacts VALUES(?,?,?,?,?,?,?,1)",
                   (self.project_id, artifact_id, self.job_id, self.revision, relative,
                    checksum, encode(meta)))
        event(db, self.project_id, self.kind, "artifact_ready", artifact_id=artifact_id,
              job_id=self.job_id, revision=self.revision, completed=completed, total=total,
              unit=unit, episode=meta.get("episode"))

    def heartbeat(self, stop):
        while not stop.wait(LEASE_SECONDS / 4):
            try:
                with tx(True) as db:
                    self.guard(db)
                    now = time.time()
                    db.execute("UPDATE jobs SET heartbeat=?,lease_until=? WHERE id=?",
                               (now, now + LEASE_SECONDS, self.job_id))
            except Exception:
                self.lost.set()
                return


def claim():
    with tx(True) as db:
        now = time.time()
        row = db.execute("""SELECT * FROM jobs WHERE state='queued' OR
                          (state='running' AND lease_until<=?) ORDER BY rowid LIMIT 1""", (now,)).fetchone()
        if not row:
            return None
        owner = uid()
        db.execute("""UPDATE jobs SET state='running',owner=?,attempts=attempts+1,
                   heartbeat=?,lease_until=?,error=NULL WHERE id=?""", (owner, now, now+LEASE_SECONDS, row["id"]))
        event(db, row["project"], row["kind"], "running", job_id=row["id"], revision=row["revision"])
        return Context(row, owner), json.loads(row["payload"])


def render_files(ctx, result):
    preview = ctx.kind in PREVIEW_JOBS
    folder = ctx.root / ("previews" if preview else "exports") / str(ctx.revision) / ctx.job_id
    if type(result["measured_duration_ms"]) is not int or result["measured_duration_ms"] <= 0:
        raise ValueError("Renderer must return measured_duration_ms")
    files = []
    seen = set()
    for kind in (("mp4",) if preview else ("mp4", "srt", "draft_json")):
        path = (ctx.root / result[kind]).resolve()
        path.relative_to(folder.resolve())
        if not path.is_file() or (not path.stat().st_size and kind != "srt") or path in seen:
            raise ValueError(f"Invalid renderer output: {kind}")
        seen.add(path)
        result[kind] = path.relative_to(ctx.root).as_posix()
        files.append((ctx.kind if preview else kind, path, sha(path)))
    result["revision"] = ctx.revision
    return files


def run_one(ctx, payload, registry):
    stop = threading.Event()
    thread = threading.Thread(target=ctx.heartbeat, args=(stop,), daemon=True)
    thread.start()
    result = error = None
    files = []
    state = "succeeded"
    try:
        if ctx.kind == "import":
            result = import_local(ctx, payload)
        elif ctx.kind == "outro":
            result = import_outro(ctx, payload)
        elif ctx.kind in registry:
            result = registry[ctx.kind].load()(ctx, payload)
        else:
            raise Problem(422, "HANDLER_REQUIRED", handler=ctx.kind)
        if ctx.kind == "export" or ctx.kind in PREVIEW_JOBS:
            files = render_files(ctx, result)
        encode(result)
    except Problem as exc:
        error, state = exc.detail, "needs_input"
    except LostLease:
        return
    except Exception as exc:
        logging.exception("job %s failed", ctx.job_id)
        error, state = {"code": "JOB_FAILED", "message": str(exc)}, "failed"
    finally:
        stop.set()
        thread.join()
    with tx(True) as db:
        ctx.guard(db)
        if state == "succeeded":
            for index, (kind, path, checksum) in enumerate(files, 1):
                ctx.record(db, f"{ctx.job_id}-{kind}", path, checksum, {"kind": kind}, index, len(files), "files")
        else:
            result = None
        db.execute("UPDATE jobs SET state=?,result=?,error=?,owner=NULL,lease_until=NULL WHERE id=?",
                   (state, encode(result), encode(error), ctx.job_id))
        event(db, ctx.project_id, ctx.kind, state, job_id=ctx.job_id, revision=ctx.revision,
              error_code=error and error["code"])
    if state == "succeeded" and ctx.kind == "import" and payload.get("auto_analyze"):
        from analysis.vision import start_analysis
        start_analysis(ctx.project_id, payload.get("analysis_options") or {})
    if state == "succeeded" and ctx.kind == "analyze":
        from timeline.jobs import maybe_auto_compose
        maybe_auto_compose(ctx.project_id)


def audit():
    # A missing/damaged artifact requeues its original immutable input.
    with tx() as db:
        rows = db.execute("""SELECT a.* FROM artifacts a JOIN jobs j ON a.job=j.id
                           WHERE j.state='succeeded'""").fetchall()
    for row in rows:
        path = home() / "projects" / row["project"] / row["path"]
        if path.is_file() and sha(path) == row["sha256"]:
            continue
        with tx(True) as db:
            db.execute("UPDATE artifacts SET ready=0 WHERE project=? AND id=?", (row["project"], row["id"]))
            job = db.execute("SELECT kind FROM jobs WHERE id=?", (row["job"],)).fetchone()
            db.execute("UPDATE jobs SET state='queued',result=NULL WHERE id=?", (row["job"],))
            event(db, row["project"], job["kind"], "queued", job_id=row["job"], error_code="ARTIFACT_DAMAGED")


def main():
    registry = handlers()
    # Pre-load job handlers on the main thread before starting background threads so native
    # extensions (NumPy/OpenBLAS, OpenCV, ONNXRuntime) initialize safely on Windows.
    for ep in registry.values():
        try:
            ep.load()
        except Exception:
            logging.exception("failed to preload handler %s", ep.name)
    # EOF on the parent's private pipe also covers an ungraceful service exit.
    if "--supervised" in sys.argv:
        def monitor():
            sys.stdin.buffer.read()
            os._exit(0)
        threading.Thread(target=monitor, daemon=True).start()
    audit()
    while True:
        work = claim()
        if work:
            try:
                run_one(*work, registry)
            except LostLease:
                pass
        else:
            time.sleep(.25)


if __name__ == "__main__":
    main()
