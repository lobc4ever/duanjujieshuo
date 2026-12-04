"""Persistent, content-addressed music library and versioned mix selection."""
import asyncio
import math
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Path as RoutePath, Request
from fastapi.responses import FileResponse
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool

from api.drafts import Strict
from api.store import (Problem, current_draft, digest, enqueue, home, revision, save_draft, tx)
from render.media import RenderError, binary, digest as file_digest, duration_ms, probe

Category = Literal["爽文", "喜剧", "悲情剧", "逆袭剧"]
CATEGORIES = ("爽文", "喜剧", "悲情剧", "逆袭剧")
MOODS = {
    "爽文": "爽文", "爽感": "爽文", "热血": "爽文", "紧张": "爽文",
    "喜剧": "喜剧", "轻松": "喜剧", "搞笑": "喜剧", "欢快": "喜剧",
    "悲情剧": "悲情剧", "悲伤": "悲情剧", "悲情": "悲情剧", "伤感": "悲情剧",
    "逆袭剧": "逆袭剧", "逆袭": "逆袭剧", "励志": "逆袭剧", "振奋": "逆袭剧",
}
FORMATS = {".wav": "wav", ".mp3": "mp3", ".flac": "flac", ".aac": "aac",
           ".m4a": "mov", ".ogg": "ogg", ".opus": "ogg"}
MAX_BYTES = 128 * 1024 * 1024
MAX_SECONDS = 1800
FINGERPRINT = r"^[a-f0-9]{64}$"
router = APIRouter()


class MixSettings(Strict):
    offset_ms: int | None = Field(default=None, ge=0)
    start_ms: int | None = Field(default=None, ge=0)
    gain_db: float = Field(default=0, ge=-90, le=30, allow_inf_nan=False)
    fade_in_ms: int = Field(default=350, ge=0, le=60000)
    fade_out_ms: int = Field(default=600, ge=0, le=60000)
    crossfade_ms: int = Field(default=100, ge=0, le=5000)
    duck_ratio: float = Field(default=2, ge=1, le=20, allow_inf_nan=False)
    duck_threshold: float = Field(default=0.125, ge=0.001, le=1, allow_inf_nan=False)
    auto_level: bool = True


class SelectMusic(Strict):
    base_rev: int = Field(ge=0)
    mode: Literal["auto", "manual", "next", "none"]
    category: Category | None = None
    mood: str | None = Field(default=None, max_length=80)
    track_id: str | None = Field(default=None, pattern=FINGERPRINT)
    settings: MixSettings | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        if (self.mode == "manual") != bool(self.track_id):
            raise ValueError("track_id is required for manual selection")
        if self.mode == "none" and any((self.category, self.mood, self.settings)):
            raise ValueError("no-music selection has no mix parameters")
        return self


class Preview(Strict):
    revision: int = Field(ge=0)
    segments: list[str] | None = Field(default=None, min_length=1, max_length=2)


def track_view(row):
    track = dict(row)
    track["id"] = track["sha256"]
    track["preview_url"] = "/music/tracks/" + track["id"] + "/audio"
    return track


@router.get("/music/library")
def library():
    with tx() as db:
        rows = db.execute("""SELECT t.*, c.category FROM music_tracks t JOIN music_categories c USING(sha256)
                             ORDER BY t.name, t.sha256""")
        columns = {name: [] for name in CATEGORIES}
        for row in rows:
            columns[row["category"]].append(track_view(row))
    return {"categories": [{"category": name, "tracks": tracks} for name, tracks in columns.items()]}


def analyse(source, folder, demuxer):
    audition = folder / "listen.m4a"
    try:
        result = subprocess.run(
            [binary("ffmpeg"), "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
             "-protocol_whitelist", "file", "-f", demuxer, "-i", str(source),
             "-map", "0:a:0", "-vn", "-t", str(MAX_SECONDS),
             "-af", "silencedetect=n=-50dB:d=0.12,ebur128", "-ac", "2", "-ar", "48000",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(audition)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=180, check=True)
        length = duration_ms(probe(audition), "audio")
    except (OSError, subprocess.SubprocessError, RenderError, KeyError, ValueError) as exc:
        raise Problem(422, "INVALID_MUSIC_AUDIO") from exc
    if not 400 <= length < MAX_SECONDS * 1000:
        raise Problem(422, "MUSIC_DURATION_OUT_OF_RANGE", min_ms=400, max_seconds=MAX_SECONDS)
    levels = re.findall(r"^\s+I:\s+(-?[\d.]+) LUFS", result.stderr, flags=re.MULTILINE)
    if not levels:
        raise Problem(422, "INVALID_MUSIC_AUDIO")
    loudness = float(levels[-1])
    silences = re.findall(r"silence_(start|end):\s*(-?[\d.]+)", result.stderr)
    start, end = 0, length
    if len(silences) > 1 and silences[0][0] == "start" and float(silences[0][1]) <= 0.001:
        start = round(1000 * float(silences[1][1]))
    if len(silences) >= 2 and silences[-1][0] == "end" and float(silences[-1][1])*1000 >= length-40:
        end = min(length, round(float(silences[-2][1])*1000))
    if end - start < 100 or loudness <= -70:
        raise Problem(422, "MUSIC_HAS_NO_USABLE_AUDIO")
    return length, loudness, start, end


def find_track(db, fingerprint):
    return db.execute("SELECT * FROM music_tracks WHERE sha256=?", (fingerprint,)).fetchone()


def catalogue(folder, source, name, suffix, category):
    fingerprint = file_digest(source)
    root = home() / "music" / fingerprint
    with tx() as db:
        known = find_track(db, fingerprint)
    if not known:
        analysis = analyse(source, folder, FORMATS[suffix])
    with tx(True) as db:
        row = find_track(db, fingerprint)
        if row is None:
            # A restart after the directory rename can adopt already published files.
            if not root.exists():
                folder.rename(root)
            db.execute("INSERT INTO music_tracks VALUES(?,?,?,?,?,?,?)",
                       (fingerprint, name, suffix, *analysis))
            row = find_track(db, fingerprint)
        added = db.execute("INSERT OR IGNORE INTO music_categories VALUES(?,?)",
                           (category, fingerprint)).rowcount
        return {"track": track_view(dict(row, category=category)), "duplicate": not bool(added)}


@router.post("/music/library/{category}/tracks")
async def import_track(category: Category, request: Request):
    name = unquote(request.headers.get("x-music-filename", "")).replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(name).suffix.lower()
    if suffix not in FORMATS or len(name) > 240 or any(ord(char) < 32 for char in name):
        raise Problem(422, "UNSUPPORTED_MUSIC_FORMAT", formats=sorted(FORMATS))
    root = home() / "music"
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root, prefix=".incoming-") as temp:
        bundle = Path(temp) / "track"
        bundle.mkdir()
        source = bundle / "source"
        size = 0
        try:
            async with asyncio.timeout(180):
                with source.open("wb") as handle:
                    async for block in request.stream():
                        size += len(block)
                        if size > MAX_BYTES:
                            raise Problem(413, "MUSIC_FILE_TOO_LARGE", max_bytes=MAX_BYTES)
                        await run_in_threadpool(handle.write, block)
        except TimeoutError as exc:
            raise Problem(408, "MUSIC_UPLOAD_TIMEOUT") from exc
        if not size:
            raise Problem(422, "INVALID_MUSIC_AUDIO")
        return await run_in_threadpool(catalogue, bundle, source, name, suffix, category)


@router.api_route("/music/tracks/{track_id}/audio", methods=["GET", "HEAD"])
def track_audio(track_id: Annotated[str, RoutePath(pattern=FINGERPRINT)]):
    with tx() as db:
        if not find_track(db, track_id):
            raise Problem(404, "MUSIC_TRACK_NOT_FOUND")
    path = home() / "music" / track_id / "listen.m4a"
    if not path.is_file():
        raise Problem(410, "MUSIC_FILE_MISSING")
    return FileResponse(path, media_type="audio/mp4")


def music_window(draft):
    body = sum(s["source_out_ms"] - s["source_in_ms"] for s in draft["segments"])
    opening = 0
    for segment in draft["segments"]:
        if segment["mode"] == "narration":
            break
        opening += segment["source_out_ms"] - segment["source_in_ms"]
    return body, opening


def select_track(db, draft, request, needed, crossfade):
    saved = draft.get("music_selection") or {}
    config = draft.get("config", {})
    if request.mode == "manual":
        row = db.execute("""SELECT t.*, c.category FROM music_tracks t JOIN music_categories c USING(sha256)
                            WHERE t.sha256=? AND (? IS NULL OR c.category=?) ORDER BY c.category LIMIT 1""",
                         (request.track_id, request.category, request.category)).fetchone()
        if not row:
            raise Problem(404, "MUSIC_TRACK_NOT_FOUND")
        return row
    category = request.category or (saved.get("category") if request.mode == "next" else None)
    mood = request.mood or draft.get("mood") or config.get("mood") or ""
    category = category or config.get("bgm_category") or MOODS.get(str(mood).strip())
    if category not in CATEGORIES:
        raise Problem(422, "MUSIC_CATEGORY_REQUIRED", categories=CATEGORIES)
    rows = db.execute("""SELECT t.*, c.category FROM music_tracks t JOIN music_categories c USING(sha256)
                         WHERE c.category=?""", (category,)).fetchall()
    if not rows:
        raise Problem(422, "MUSIC_CATEGORY_EMPTY", category=category)
    def rank(row):
        usable = row["usable_end_ms"] - row["usable_start_ms"]
        # Prefer coverage in one pass, then fewer loop joins, with a stable fingerprint tiebreaker.
        loops = math.ceil(max(0, needed - usable) / max(1, usable - min(crossfade, usable // 3)))
        return loops, abs(usable - needed), row["sha256"]

    ordered = sorted(rows, key=rank)
    if request.mode == "next":
        current = next((i for i, row in enumerate(ordered) if row["sha256"] == saved.get("track_id")), -1)
        if current == 0 and len(ordered) == 1:
            raise Problem(422, "MUSIC_NO_ALTERNATIVE", category=category)
        return ordered[(current + 1) % len(ordered)]
    return ordered[0]


def project_asset(pid, track):
    fingerprint = track["sha256"]
    asset_id = "bgm-" + fingerprint
    relative = Path("assets") / (asset_id + track["format"])
    path = home() / "projects" / pid / relative
    if not path.is_file() or file_digest(path) != fingerprint:
        path.parent.mkdir(parents=True, exist_ok=True)
        source = home() / "music" / fingerprint / "source"
        if not source.is_file():
            raise Problem(410, "MUSIC_FILE_MISSING", track_id=fingerprint)
        with TemporaryDirectory(dir=path.parent, prefix=".music-") as tmp:
            candidate = Path(tmp) / "track"
            shutil.copyfile(source, candidate)
            if file_digest(candidate) != fingerprint:
                raise Problem(410, "MUSIC_FINGERPRINT_CHANGED", track_id=fingerprint)
            try:
                candidate.rename(path)
            except FileExistsError:
                if file_digest(path) != fingerprint:
                    candidate.replace(path)
    return {"id": asset_id, "kind": "bgm", "path": relative.as_posix(),
            "sha256": fingerprint, "duration_ms": track["duration_ms"]}


@router.put("/projects/{pid}/music")
def set_music(pid: str, request: SelectMusic):
    with tx() as db:
        draft = current_draft(db, pid, request.base_rev)
        body, opening = music_window(draft)
        settings = request.settings or MixSettings()
        start = opening if settings.start_ms is None else settings.start_ms
        if start > body:
            raise Problem(422, "MUSIC_START_OUT_OF_RANGE", body_ms=body)
        track = (None if request.mode == "none" else
                 select_track(db, draft, request, body - start, settings.crossfade_ms))
    selection = {"mode": request.mode}
    mix = None
    assets = [a for a in draft["assets"] if a["kind"] != "bgm"]
    if track is not None:
        track_id = track["sha256"]
        first, last = track["usable_start_ms"], track["usable_end_ms"]
        offset = first if settings.offset_ms is None else settings.offset_ms
        if not first <= offset < last:
            raise Problem(422, "MUSIC_OFFSET_OUT_OF_RANGE", start_ms=first, end_ms=last)
        asset = project_asset(pid, track)
        assets.append(asset)
        selection.update(track_id=track_id, category=track["category"], name=track["name"])
        mix = settings.model_dump(exclude_none=True)
        mix.update(asset_id=asset["id"], offset_ms=offset, loop_start_ms=first, loop_end_ms=last)
    draft.update(revision=request.base_rev + 1, parent_revision=request.base_rev, bgm=mix, assets=assets,
                 music_selection=selection, music_revision=digest({"selection": selection, "bgm": mix}))
    with tx(True) as db:
        current_draft(db, pid, request.base_rev)
        save_draft(db, pid, draft)
    return draft


@router.post("/projects/{pid}/music/previews", status_code=202)
def preview(pid: str, request: Preview):
    with tx(True) as db:
        draft = revision(db, pid, request.revision)
        if not draft["segments"]:
            raise Problem(422, "EMPTY_DRAFT")
        kind = "mix_preview"
        if request.segments is not None:
            ids = [item["segment_id"] for item in draft["segments"]]
            start = ids.index(request.segments[0]) if request.segments[0] in ids else len(ids)
            end = start + len(request.segments)
            if request.segments != ids[start:end]:
                raise Problem(422, "PREVIEW_SEGMENTS_NOT_ADJACENT")
            draft.update(segments=draft["segments"][start:end], outro=None, bgm=None)
            kind = "segment_preview"
        payload = dict(schema_version=1, draft=draft, revision=request.revision, render_params={})
        active = db.execute("""SELECT id FROM jobs WHERE project=? AND kind=?
                            AND input_hash=? AND state IN ('queued','running','succeeded')
                            ORDER BY rowid DESC LIMIT 1""", (pid, kind, digest(payload))).fetchone()
        job_id = active["id"] if active else enqueue(db, pid, kind, request.revision, payload)
    return {"job_id": job_id, "revision": request.revision}
