import asyncio
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import Field, model_validator

from analysis.vision import (
    get_analysis_detail,
    get_analysis_evidence,
    get_analysis_shots,
    get_analysis_subtitles,
    resolve_frame_file,
    start_analysis,
    update_subtitle_track,
    vision_extra_frames,
    vision_next,
    vision_report,
    vision_submit,
)
from api.drafts import Edit, Strict, apply
from api.music import router as music_router
from timeline.api import SpeechSettings, router as timeline_router
from api.store import (Problem, artifact_rows, current_draft, digest, encode, enqueue, event, home,
                       initialize, job_view, origin, project, revision, save_draft, snapshot, token, tx, uid)

MUSIC_PAGES = {"/workbench/music": ("music.html", "text/html"),
               "/workbench/music.css": ("music.css", "text/css"),
               "/workbench/music.js": ("music.js", "application/javascript")}


@asynccontextmanager
async def lifespan(app):
    initialize()
    app.state.secret = token()
    async def supervise():
        while True:
            process = await asyncio.to_thread(subprocess.Popen, [sys.executable, "-m", "worker.runner",
                                               "--supervised"], stdin=subprocess.PIPE)
            try:
                while process.poll() is None:
                    await asyncio.sleep(.5)
            finally:
                process.stdin.close()
                await asyncio.to_thread(process.wait)
            await asyncio.sleep(2)
    task = asyncio.create_task(supervise())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Duanju", version="1", lifespan=lifespan)
app.include_router(timeline_router)
app.include_router(music_router)


@app.exception_handler(Problem)
async def problem(request, exc):
    return JSONResponse(exc.detail, status_code=exc.status)


@app.middleware("http")
async def local_session(request: Request, call_next):
    base = origin()
    if request.headers.get("host") != base.split("//")[1] or request.headers.get("origin", base) != base:
        return JSONResponse({"code": "LOCAL_ORIGIN_REQUIRED"}, status_code=403)
    public = request.url.path in {"/health", "/workbench", "/session"} or request.url.path in MUSIC_PAGES
    expected = app.state.secret
    bearer = request.headers.get("authorization", "")
    cookie = request.cookies.get("duanju_session", "")
    if not public and not (hmac.compare_digest(bearer.encode(), ("Bearer " + expected).encode()) or
                           hmac.compare_digest(cookie.encode(), session_cookie().encode())):
        return JSONResponse({"code": "SESSION_REQUIRED"}, status_code=401)
    if not public and not bearer and request.method not in {"GET", "HEAD"} and request.headers.get("origin") != base:
        return JSONResponse({"code": "LOCAL_ORIGIN_REQUIRED"}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def sign(value):
    return hmac.new(app.state.secret.encode(), value.encode(), hashlib.sha256).hexdigest()


def session_cookie():
    return sign("browser-session-v1")


@app.get("/health")
def health(challenge: Annotated[str, Query(pattern="^[0-9a-f]{32}$")]):
    return {"proof": sign("health:" + challenge)}


@app.post("/stop")
def stop():
    app.state.server.should_exit = True
    return {"stopping": True}


@app.post("/session")
def session(request: Request):
    ticket = request.headers.get("authorization", "").removeprefix("Bearer ")
    with tx(True) as db:
        consumed = db.execute("DELETE FROM tickets WHERE hash=? AND expires>?", (digest(ticket), time.time()))
        if consumed.rowcount != 1:
            raise Problem(401, "WORKBENCH_LINK_EXPIRED")
    response = Response(status_code=204)
    response.set_cookie("duanju_session", session_cookie(), httponly=True, samesite="strict")
    return response


@app.get("/workbench", response_class=HTMLResponse)
def workbench():
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>短剧解说 · 素材与剧情证据回看</title>
<style>
body{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:16px;background:#11141a;color:#e7ecf2}
.grid{display:grid;grid-template-columns:minmax(340px,1.15fr) minmax(320px,1fr);gap:16px;align-items:start}
.panel{background:#191f2a;border:1px solid #2a3342;border-radius:10px;padding:12px}
.video-wrap{position:relative;display:inline-block;max-width:100%}
#player{display:block;max-width:100%;max-height:66vh;background:#000;border-radius:6px}
#overlay{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none}
.cards{display:flex;flex-direction:column;gap:10px;max-height:66vh;overflow:auto}
.card{background:#212938;border:1px solid #334057;border-radius:8px;padding:10px;cursor:pointer}
.card:hover{border-color:#6aa8ff}
.meta{font-size:12px;color:#9fb0c8;margin-bottom:4px}
.badge{display:inline-block;font-size:11px;padding:2px 6px;border-radius:4px;background:#2f3d56;color:#c9ddff;margin-right:6px}
.badge.warn{background:#5a371e;color:#ffd09e}
.thumbs{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.thumbs img{height:52px;border-radius:4px;border:1px solid #3b4b66}
button,select{background:#242e40;color:#eef4ff;border:1px solid #3d4d68;border-radius:6px;padding:6px 10px}
</style>
<h1>短剧解说 · 素材与剧情证据回看</h1>
<p id="status"></p><a href="/workbench/music" id="music">配乐与混音</a>
<div class="grid">
 <div class="panel">
  <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
   <select aria-label="选择原片" id="sources"></select>
   <span id="timecode" class="meta"></span>
  </div>
  <div class="video-wrap"><video id="player" controls></video><canvas id="overlay"></canvas></div>
  <div id="vision-status" class="meta" style="margin-top:8px"></div>
 </div>
 <div class="panel">
  <h2 style="margin:0 0 8px 0;font-size:16px">精彩点与证据（点击回看原片）</h2>
  <div id="highlights" class="cards"><div class="meta">暂无分析证据</div></div>
 </div>
</div>
<script>
(async () => {
 const id = new URLSearchParams(location.search).get('project');
 const token = location.hash.slice(1);
 if (token) {
   history.replaceState(null, '', location.pathname + location.search);
   const r = await fetch('/session', {method:'POST', headers:{Authorization:'Bearer '+token}});
   if (!r.ok) throw Error('会话无效，请从 CLI 重新打开。');
 }
 const path = '/projects/' + encodeURIComponent(id);
 if (id) document.querySelector('#music').href += '?project=' + encodeURIComponent(id);
 const sel = document.querySelector('#sources'), player = document.querySelector('#player');
 const canvas = document.querySelector('#overlay'), tc = document.querySelector('#timecode');
 let assetUrls = {}, subTracks = [], stopAtSec = null;
 const fmt = ms => (ms / 1000).toFixed(2) + 's';
 function drawBoxes() {
   const curAsset = Object.entries(assetUrls).find(([,u]) => u === sel.value)?.[0];
   const rect = player.getBoundingClientRect();
   canvas.width = Math.max(1, Math.round(rect.width));
   canvas.height = Math.max(1, Math.round(rect.height));
   const ctx = canvas.getContext('2d');
   ctx.clearRect(0, 0, canvas.width, canvas.height);
   const nowMs = Math.round(player.currentTime * 1000);
   tc.textContent = (curAsset || '') + ' @ ' + fmt(nowMs);
   if (stopAtSec !== null && player.currentTime >= stopAtSec) { player.pause(); stopAtSec = null; }
   if (!curAsset) return;
   ctx.strokeStyle = '#53e38a'; ctx.lineWidth = 2; ctx.setLineDash([5, 3]);
   for (const t of subTracks) {
     if (t.cleared || t.asset_id !== curAsset) continue;
     if (nowMs >= t.start_ms && nowMs < t.end_ms) {
       const [x, y, w, h] = t.rect;
       ctx.strokeRect(x * canvas.width, y * canvas.height, w * canvas.width, h * canvas.height);
     }
   }
 }
 player.addEventListener('timeupdate', drawBoxes);
 window.addEventListener('resize', drawBoxes);
 function jumpTo(assetId, inMs, outMs) {
   const url = assetUrls[assetId];
   if (!url) return;
   stopAtSec = outMs ? outMs / 1000 : null;
   const seekAndPlay = () => { player.currentTime = inMs / 1000; player.play().catch(()=>{}); drawBoxes(); };
   if (sel.value !== url) {
     sel.value = url;
     player.src = url;
     player.addEventListener('loadedmetadata', seekAndPlay, {once: true});
   } else {
     seekAndPlay();
   }
 }
 async function refreshEvidence() {
   const r = await fetch(path + '/analysis/evidence');
   if (!r.ok) return;
   const ev = await r.json();
   subTracks = ev.subtitle_tracks || [];
   const box = document.querySelector('#highlights');
   box.innerHTML = '';
   const items = (ev.highlights && ev.highlights.length) ? ev.highlights : (ev.events || []);
   if (!items.length) { box.innerHTML = '<div class="meta">暂无证据事件</div>'; return; }
   for (const item of items) {
     const div = document.createElement('div');
     div.className = 'card';
     const meta = document.createElement('div');
     meta.className = 'meta';
     meta.innerHTML = '<span class="badge">第'+item.episode+'集</span>' +
       '<span class="badge">'+fmt(item.source_in_ms)+' – '+fmt(item.source_out_ms)+'</span>' +
       '<span class="badge">置信度 '+(item.confidence ?? 0).toFixed(2)+'</span>' +
       (item.needs_review ? '<span class="badge warn">待核对</span>' : '');
     const title = document.createElement('div');
     title.textContent = item.summary || item.action || '';
     const reason = document.createElement('div');
     reason.className = 'meta';
     reason.textContent = item.reason ? ('入选理由：' + item.reason) : '';
     div.append(meta, title, reason);
     if (item.frames && item.frames.length) {
       const th = document.createElement('div');
       th.className = 'thumbs';
       for (const f of item.frames.slice(0, 4)) {
         const img = document.createElement('img');
         img.src = f.url; img.title = f.frame_id + ' @ ' + fmt(f.source_ms);
         th.append(img);
       }
       div.append(th);
     }
     div.onclick = () => jumpTo(item.asset_id, item.source_in_ms, item.source_out_ms);
     box.append(div);
   }
 }
 async function refresh() {
   const r = await fetch(path);
   if (!r.ok) throw Error('读取项目失败 ' + r.status);
   const data = await r.json();
   document.querySelector('#status').textContent = '版本 ' + data.revision + ' · ' + data.state;
   for (const a of data.artifacts.filter(a => a.kind === 'source')) {
     assetUrls[a.id] = a.url;
     if (!Array.from(sel.options).some(o => o.value === a.url)) sel.add(new Option(a.name, a.url));
   }
   if (sel.value && !player.getAttribute('src')) player.src = sel.value;
   if (data.analysis) {
     const c = data.analysis.counts;
     const label = data.analysis.vision_state === 'awaiting_caller_vision' ? '等调用方智能体读帧'
       : data.analysis.vision_state === 'needs_vision_input' ? '等待恢复读图能力'
       : data.analysis.vision_state === 'complete' ? '读帧已完成' : data.analysis.vision_state;
     document.querySelector('#vision-status').textContent =
       '分析状态：' + label + ' · 已回传批次 ' + c.vision_batches_submitted + '/' + c.vision_batches_total +
       ' · 镜头 ' + c.shots + ' · 服务端视觉推理请求 ' + data.analysis.vision_inference_requests;
     await refreshEvidence();
   }
   return data.event_watermark;
 }
 sel.onchange = () => { stopAtSec = null; player.src = sel.value; };
 const seq = await refresh();
 const events = new EventSource(path + '/events?after=' + seq);
 events.onmessage = refresh;
})().catch(e => document.querySelector('#status').textContent = e.message);
</script></html>"""


@app.get("/workbench/music", include_in_schema=False)
@app.get("/workbench/music.css", include_in_schema=False)
@app.get("/workbench/music.js", include_in_schema=False)
def music_page(request: Request):
    name, content_type = MUSIC_PAGES[request.url.path]
    return FileResponse(Path(__file__).parent / "static" / name, media_type=content_type)


class Source(Strict):
    files: list[str] | None = None
    directory: str | None = None

    @model_validator(mode="after")
    def check_paths(self):
        if bool(self.files) == bool(self.directory):
            raise ValueError("specify ordered files or directory")
        paths = self.files or [self.directory]
        if not all(Path(p).is_absolute() and not p.replace(chr(92), "/").startswith("//") for p in paths):
            raise ValueError("source paths must be absolute local paths")
        return self


class Create(Strict):
    request_id: str = Field(min_length=1, max_length=256)
    source: Source
    style: str = ""
    bgm_category: str | None = None
    outro_path: str | None = None
    voice_files: dict[Annotated[str, Field(pattern=r"^voice-[a-zA-Z0-9_-]{1,64}$")], str] = Field(default_factory=dict)
    auto_analyze: bool = False
    auto_draft: bool = False
    tts: SpeechSettings | None = None
    analysis_options: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def local_media(self):
        paths = list(self.voice_files.values())
        if self.outro_path is not None:
            paths.append(self.outro_path)
        if any(not Path(p).is_absolute() or p.replace(chr(92), "/").startswith("//") for p in paths):
            raise ValueError("voice and outro paths must be absolute local files")
        return self


@app.post("/projects", status_code=202)
def create(body: Create):
    # Preserve the idempotency hash of requests created before optional fields existed.
    excluded = set()
    if not body.voice_files:
        excluded.add("voice_files")
    if not body.auto_analyze:
        excluded.add("auto_analyze")
    if not body.auto_draft:
        excluded.add("auto_draft")
    if body.tts is None:
        excluded.add("tts")
    if not body.analysis_options:
        excluded.add("analysis_options")
    hashed = digest(body.model_dump(exclude=excluded))
    with tx(True) as db:
        p = db.execute("SELECT * FROM projects WHERE request_id=?", (body.request_id,)).fetchone()
        if p:
            if hashed != p["input_hash"]:
                raise Problem(409, "REQUEST_ID_CONFLICT")
            pid, jid = p["id"], p["import_id"]
        else:
            pid, jid = uid(), uid()
            config = body.model_dump(exclude={"source", "request_id", "voice_files", "auto_analyze", "analysis_options"})
            db.execute("INSERT INTO projects VALUES(?,?,?,?,0,?)",
                       (pid, body.request_id, hashed, encode(config), jid))
            draft = dict(schema_version=1, project_id=pid, revision=0, parent_revision=None,
                         segments=[], assets=[], config=config)
            db.execute("INSERT INTO revisions VALUES(?,0,?)", (pid, encode(draft)))
            inputs = dict(source=body.source.model_dump(exclude_none=True), voice_files=body.voice_files,
                          outro_path=body.outro_path)
            if body.auto_analyze or body.auto_draft:
                inputs["auto_analyze"] = True
                inputs["analysis_options"] = body.analysis_options
            enqueue(db, pid, "import", 0, inputs, jid)
        ticket = uid()
        db.execute("DELETE FROM tickets WHERE expires<=?", (time.time(),))
        db.execute("INSERT INTO tickets VALUES(?,?)", (digest(ticket), time.time()+300))
    return dict(project_id=pid, job_id=jid, workbench_url=f"{origin()}/workbench?project={pid}#{ticket}")


@app.get("/projects/{pid}")
def status(pid: str):
    with tx() as db:
        return snapshot(db, pid)


@app.get("/projects/{pid}/events")
def events(pid: str, request: Request, after: int = Query(default=0, ge=0)):
    with tx() as db:
        project(db, pid)
    try:
        cursor = max(after, int(request.headers.get("last-event-id", 0)))
    except ValueError:
        raise Problem(422, "INVALID_EVENT_CURSOR")
    async def stream():
        nonlocal cursor
        last = 0.
        while True:
            with tx() as db:
                rows = db.execute("SELECT seq,body FROM events WHERE project=? AND seq>? ORDER BY seq LIMIT 128",
                                  (pid, cursor)).fetchall()
            for row in rows:
                cursor = row["seq"]
                data = encode(dict(seq=cursor, **json.loads(row["body"])))
                yield f"id: {cursor}\ndata: {data}\n\n"
            if not rows:
                if time.monotonic() - last >= 10:
                    yield ": keepalive\n\n"
                    last = time.monotonic()
                await asyncio.sleep(.3)
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/projects/{pid}/revisions/{rev}")
def read_revision(pid: str, rev: int):
    with tx() as db:
        return revision(db, pid, rev)


@app.patch("/projects/{pid}/draft")
def edit(pid: str, body: Edit):
    with tx(True) as db:
        draft = current_draft(db, pid, body.base_rev)
        media = [a for a in artifact_rows(db, pid) if a["kind"] in {"source", "voice", "outro"}]
        sources = {a["id"]: a["duration_ms"] for a in media if a["kind"] == "source"}
        updated = apply(draft, body, sources)
        voices = {a["id"] for a in media if a["kind"] == "voice"}
        for s in updated["segments"]:
            if s.get("voice_asset_id") and s["voice_asset_id"] not in voices:
                raise Problem(422, "VOICE_ASSET_NOT_FOUND", segment_id=s["segment_id"])
        updated["assets"] = [{k: a[k] for k in ("id", "kind", "path", "episode", "sha256", "duration_ms") if k in a}
                             for a in media]
        updated["assets"].extend(a for a in draft["assets"] if a.get("kind") == "bgm")
        if any(a["kind"] == "outro" for a in media):
            updated["outro"] = {"asset_id": "outro", "audio": "keep"}
        if updated.get("generation"):
            from timeline.diagnostics import diagnose
            updated["diagnostics"] = diagnose(updated)
        save_draft(db, pid, updated)
        if updated.get("generation") and any(s["mode"] == "narration" and not s.get("voice_asset_id") for s in updated["segments"]):
            from timeline.jobs import queue_voice
            return {**updated, "job_id": queue_voice(db, pid, updated)}
        return updated


@app.api_route("/projects/{pid}/artifacts/{aid}", methods=["GET", "HEAD"])
def media(pid: str, aid: str):
    with tx() as db:
        row = db.execute("SELECT path FROM artifacts WHERE project=? AND id=? AND ready=1", (pid, aid)).fetchone()
    if not row:
        raise Problem(404, "ARTIFACT_NOT_FOUND")
    path = home() / "projects" / pid / row["path"]
    if not path.is_file():
        raise Problem(410, "ARTIFACT_MISSING")
    return FileResponse(path)


@app.get("/jobs/{jid}")
def job(jid: str):
    with tx() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row:
            raise Problem(404, "JOB_NOT_FOUND")
        return job_view(row)


@app.post("/projects/{pid}/selection", status_code=202)
def order(pid: str, body: Source):
    with tx(True) as db:
        jid = project(db, pid)["import_id"]
        row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if row["state"] != "needs_input" or artifact_rows(db, pid, include_damaged=True):
            raise Problem(409, "SELECTION_LOCKED")
        payload = {**json.loads(row["payload"]), "source": body.model_dump(exclude_none=True)}
        db.execute("DELETE FROM selections WHERE job=?", (jid,))
        db.execute("UPDATE jobs SET state='queued',payload=?,input_hash=?,error=NULL WHERE id=?",
                   (encode(payload), digest(payload), jid))
        event(db, pid, "import", "queued", job_id=jid)
        return {"job_id": jid}


@app.post("/jobs/{jid}/retry", status_code=202)
def retry(jid: str):
    with tx(True) as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row:
            raise Problem(404, "JOB_NOT_FOUND")
        if row["state"] not in {"needs_input", "failed"}:
            raise Problem(409, "JOB_NOT_RETRYABLE")
        db.execute("UPDATE jobs SET state='queued',error=NULL WHERE id=?", (jid,))
        event(db, row["project"], row["kind"], "queued", job_id=jid)
        return {"job_id": jid}


class Export(Strict):
    revision: int = Field(ge=0)
    render_params: dict = Field(default_factory=dict)
    music_revision: str | None = None


@app.post("/projects/{pid}/exports", status_code=202)
def export(pid: str, body: Export):
    with tx(True) as db:
        draft = revision(db, pid, body.revision)
        if not draft["segments"]:
            raise Problem(422, "EMPTY_DRAFT")
        payload = dict(schema_version=1, draft=draft, **body.model_dump())
        return {"job_id": enqueue(db, pid, "export", body.revision, payload), "revision": body.revision}


class AnalyzeRequest(Strict):
    options: dict = Field(default_factory=dict)
    force: bool = False


class VisionFramesRequest(Strict):
    shot_id: str = Field(min_length=1, max_length=128)
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, gt=0)
    count: int = Field(default=4, ge=1, le=12)
    interval_ms: int | None = Field(default=None, ge=50)


class VisionShotObservation(Strict):
    shot_id: str = Field(min_length=1, max_length=128)
    status: Literal["observed", "uncertain"] = "observed"
    frame_ids: list[str] = Field(default_factory=list)
    observation: str = ""
    reason: str | None = None
    characters: list[str] | None = None
    actions: list[str] | None = None
    scene_change: bool | None = None
    emotion: str | None = None
    conflict: bool | None = None
    cause: str | None = None
    effect: str | None = None
    unresolved_question: str | None = None


class VisionSubmitRequest(Strict):
    project_id: str | None = None
    batch_id: str = Field(min_length=1, max_length=128)
    input_hash: str = Field(min_length=1, max_length=256)
    shots: list[VisionShotObservation] = Field(min_length=1)


class VisionReportRequest(Strict):
    batch_id: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=128)
    message: str = ""
    input_hash: str | None = None


class SubtitlePatchRequest(Strict):
    rect: list[float] | None = Field(default=None, min_length=4, max_length=4)
    text: str | None = None
    cleared: bool | None = None


@app.post("/projects/{pid}/analyze", status_code=202)
def analyze(pid: str, body: AnalyzeRequest):
    return start_analysis(pid, body.options, force=body.force)


@app.get("/projects/{pid}/analysis")
def analysis_detail(pid: str):
    return get_analysis_detail(pid)


@app.get("/projects/{pid}/analysis/shots")
def analysis_shots(pid: str):
    return get_analysis_shots(pid)


@app.get("/projects/{pid}/analysis/subtitles")
def analysis_subtitles(pid: str):
    return get_analysis_subtitles(pid)


@app.patch("/projects/{pid}/analysis/subtitles/{track_id}")
def analysis_subtitle_patch(pid: str, track_id: str, body: SubtitlePatchRequest):
    return update_subtitle_track(pid, track_id, rect=body.rect, text=body.text, cleared=body.cleared)


@app.get("/projects/{pid}/analysis/evidence")
def analysis_evidence(pid: str):
    return get_analysis_evidence(pid)


@app.api_route("/projects/{pid}/analysis/frames/{frame_id}", methods=["GET", "HEAD"])
def analysis_frame(pid: str, frame_id: str):
    return FileResponse(resolve_frame_file(pid, frame_id), media_type="image/jpeg")


@app.post("/projects/{pid}/vision/next")
def vision_next_route(pid: str):
    result = vision_next(pid)
    if result.get("state") == "complete":
        from timeline.jobs import maybe_auto_compose
        result["compose"] = maybe_auto_compose(pid)
    return result


@app.post("/projects/{pid}/vision/frames")
def vision_frames_route(pid: str, body: VisionFramesRequest):
    return vision_extra_frames(
        pid,
        body.shot_id,
        start_ms=body.start_ms,
        end_ms=body.end_ms,
        count=body.count,
        interval_ms=body.interval_ms,
    )


@app.post("/projects/{pid}/vision/submit")
def vision_submit_route(pid: str, body: VisionSubmitRequest):
    result = vision_submit(pid, body.model_dump())
    if result.get("all_batches_complete"):
        from timeline.jobs import maybe_auto_compose
        result["compose"] = maybe_auto_compose(pid)
    return result


@app.post("/projects/{pid}/vision/report")
def vision_report_route(pid: str, body: VisionReportRequest):
    return vision_report(pid, body.batch_id, body.code, message=body.message, input_hash=body.input_hash)


def main():
    # Bind before starting the worker so concurrent CLI launches share one service.
    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", int(origin().rsplit(":", 1)[1])))
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, access_log=False,
                                               timeout_graceful_shutdown=3))
        app.state.server = server
        asyncio.run(server.serve(sockets=[sock]))


if __name__ == "__main__":
    main()
