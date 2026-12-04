import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from api.store import Problem, digest, enqueue, event, home, origin, project, tx, uid
from worker.media import EXTENSIONS

router = APIRouter()
STATIC_ROOT = Path(__file__).parent / "static" / "workbench"
WORKBENCH_PAGES = {
    "/workbench": "index.html",
    "/workbench/app.js": "app.js",
    "/workbench/app.css": "app.css",
}
MAX_OUTRO_BYTES = 512 * 1024 * 1024


@router.get("/workbench", include_in_schema=False)
@router.get("/workbench/app.js", include_in_schema=False)
@router.get("/workbench/app.css", include_in_schema=False)
def page(request: Request):
    return FileResponse(STATIC_ROOT / WORKBENCH_PAGES[request.url.path])


def workbench_url(db, pid):
    ticket = uid()
    db.execute("DELETE FROM tickets WHERE expires<=?", (time.time(),))
    db.execute("INSERT INTO tickets VALUES(?,?)", (digest(ticket), time.time() + 300))
    return f"{origin()}/workbench?project={pid}#{ticket}"


@router.post("/projects/{pid}/workbench")
def reopen(pid: str):
    with tx(True) as db:
        project(db, pid)
        return {"project_id": pid, "workbench_url": workbench_url(db, pid)}


def register_outro(pid, staged, checksum, name, size):
    relative = Path("outros") / (checksum + Path(name).suffix.lower())
    root = home() / "projects" / pid
    aid = f"outro-{checksum}"
    with tx(True) as db:
        ready = db.execute("SELECT job, path, ready FROM artifacts WHERE project=? AND id=?",
                           (pid, aid)).fetchone()
        if ready and ready["ready"] and (root / ready["path"]).is_file():
            return {"job_id": ready["job"], "asset_id": aid}
        pending = db.execute(
            """SELECT id, state, payload FROM jobs WHERE project=? AND kind='outro'
               AND json_extract(payload,'$.asset_id')=? ORDER BY rowid DESC LIMIT 1""", (pid, aid),
        ).fetchone()
        if pending:
            path = root / json.loads(pending["payload"])["path"]
            if not path.is_file() or pending["state"] not in {"queued", "running"}:
                os.replace(staged, path)
            job_id = pending["id"]
            if pending["state"] not in {"queued", "running"}:
                db.execute("UPDATE jobs SET state='queued', error=NULL WHERE id=?", (job_id,))
                db.execute("UPDATE artifacts SET ready=0 WHERE project=? AND id=?", (pid, aid))
                event(db, pid, "outro", "queued", job_id=job_id)
            return {"job_id": job_id, "asset_id": aid}
        os.replace(staged, root / relative)
        payload = dict(asset_id=aid, path=relative.as_posix(), sha256=checksum, name=name, bytes=size)
        job_id = enqueue(db, pid, "outro", project(db, pid)["revision"], payload)
    return {"job_id": job_id, "asset_id": aid}


@router.post("/projects/{pid}/outros", status_code=202)
async def upload_outro(pid: str, request: Request):
    with tx() as db:
        project(db, pid)
    name = unquote(request.headers.get("x-outro-filename", "")).replace("\\", "/").rsplit("/", 1)[-1]
    if Path(name).suffix.lower() not in EXTENSIONS or len(name) > 240 or any(ord(c) < 32 for c in name):
        raise Problem(422, "OUTRO_FORMAT_UNSUPPORTED")
    root = home() / "projects" / pid / "outros"
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix=".incoming-") as scratch:
        staged = Path(scratch) / "upload"
        size = 0
        checksum = hashlib.sha256()
        try:
            async with asyncio.timeout(180):
                with staged.open("wb") as stream:
                    async for block in request.stream():
                        size += len(block)
                        if size > MAX_OUTRO_BYTES:
                            raise Problem(413, "OUTRO_FILE_TOO_LARGE")
                        checksum.update(block)
                        await run_in_threadpool(stream.write, block)
        except TimeoutError as exc:
            raise Problem(408, "OUTRO_UPLOAD_TIMEOUT") from exc
        if not size:
            raise Problem(422, "OUTRO_FILE_EMPTY")
        return await run_in_threadpool(register_outro, pid, staged, checksum.hexdigest(), name, size)
