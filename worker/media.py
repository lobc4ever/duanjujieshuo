import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from api.store import Problem, uid

EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".ts"}
VOICE_EXTENSIONS = {".wav", ".flac", ".mp3", ".aac", ".m4a"}


def candidates(source):
    if source.get("files"):
        paths = [Path(p) for p in source["files"]]
    else:
        directory = Path(source["directory"])
        if not directory.is_dir():
            raise Problem(422, "SOURCE_DIRECTORY_MISSING", path=str(directory))
        paths = [p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in EXTENSIONS]
        def episode(path):
            found = re.search(r"(?:第\s*|(?:ep(?:isode)?|e)\s*[-_. ]*)(\d+)", path.stem, re.I)
            numbers = re.findall(r"\d+", path.stem)
            return int(found[1]) if found else int(numbers[-1]) if numbers else 0
        paths.sort(key=lambda p: (episode(p), p.name.casefold()))
        numbers = [episode(p) for p in paths]
        if paths and (numbers[0] != 1 or len(numbers) != len(set(numbers))):
            raise Problem(422, "EPISODE_ORDER_REQUIRED", candidates=[
                dict(path=str(p), episode=episode(p), bytes=p.stat().st_size) for p in paths])
    if not paths or len(set(paths)) != len(paths):
        raise Problem(422, "INVALID_FILE_SELECTION")
    return paths


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def probe(path, kind):
    tool = os.environ.get("DUANJU_FFPROBE") or os.environ.get("FFPROBE") or shutil.which("ffprobe")
    if not tool:
        raise Problem(422, "FFPROBE_MISSING")
    args = [tool, "-v", "error", "-protocol_whitelist", "file",
            "-format_whitelist", "mov,matroska,webm,avi,mpegts,wav,flac,mp3,aac", "-of", "json"]
    def read(options):
        res = subprocess.run([*args, *options, str(path)], capture_output=True, timeout=120)
        if res.returncode:
            raise Problem(422, "MEDIA_PROBE_FAILED", file=path.name)
        return json.loads(res.stdout)
    info = read(["-show_format", "-show_streams"])
    if kind == "voice":
        tracks = [s for s in info["streams"] if s["codec_type"] == "audio"]
        if not tracks:
            raise Problem(422, "AUDIO_STREAM_MISSING", file=path.name)
        return dict(duration_ms=round(float(info["format"]["duration"]) * 1000), audio=tracks)
    videos = [s for s in info["streams"] if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    if not videos:
        raise Problem(422, "VIDEO_STREAM_MISSING", file=path.name)
    video = videos[0]
    duration_ms = round(float(video.get("duration") or info["format"]["duration"]) * 1000)
    frames = read(["-select_streams", str(video["index"]), "-read_intervals", "%+#64",
                   "-show_frames", "-show_entries", "frame=best_effort_timestamp"])
    pts = next((f["best_effort_timestamp"] for f in frames["frames"] if "best_effort_timestamp" in f), None)
    if duration_ms <= 0 or pts is None:
        raise Problem(422, "INVALID_VIDEO_TIMING", file=path.name)
    rotation = next((d["rotation"] for d in video.get("side_data_list", []) if "rotation" in d),
                    video.get("tags", {}).get("rotate", 0))
    return dict(duration_ms=duration_ms, video=video, audio=[s for s in info["streams"]
                if s["codec_type"] == "audio"], first_pts=pts, rotation=int(rotation))


def import_local(ctx, payload):
    paths = ctx.selection(payload["source"])
    folder = ctx.root / "assets"
    folder.mkdir(parents=True, exist_ok=True)
    ready = ctx.artifacts()
    media = [(f"ep{ep:04d}", "source", path, {"episode": ep}) for ep, path in enumerate(paths, 1)]
    media.extend((key, "voice", Path(path), {}) for key, path in payload.get("voice_files", {}).items())
    if payload.get("outro_path"):
        media.append(("outro", "outro", Path(payload["outro_path"]), {}))
    for index, (aid, kind, source, attrs) in enumerate(media, 1):
        existing = ready.get(aid)
        if existing and existing["ready"] and ctx.valid(existing):
            continue
        extensions = VOICE_EXTENSIONS if kind == "voice" else EXTENSIONS
        if not source.is_absolute() or source.suffix.lower() not in extensions or not source.is_file():
            raise Problem(422, "SOURCE_FILE_UNAVAILABLE", path=str(source))
        tmp = folder / (uid() + ".part")
        try:
            checksum = hashlib.sha256()
            with source.open("rb") as src, tmp.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    ctx.check()
                    dst.write(chunk)
                    checksum.update(chunk)
            fingerprint = checksum.hexdigest()
            if existing and existing["sha256"] != fingerprint:
                raise Problem(422, "SOURCE_FINGERPRINT_CHANGED", path=str(source), asset_id=aid)
            target = folder / (fingerprint + source.suffix.lower())
            if target.is_file() and sha(target) == fingerprint:
                tmp.unlink()
            else:
                os.replace(tmp, target)
            meta = dict(kind=kind, name=source.name, bytes=target.stat().st_size, **attrs, **probe(target, kind))
            unit = "episodes" if len(media) == len(paths) else "files"
            ctx.publish(aid, target, fingerprint, meta, index, len(media), unit=unit)
        finally:
            tmp.unlink(missing_ok=True)
    return {"episodes": len(paths)}


def import_outro(ctx, payload):
    path = ctx.root / payload["path"]
    if not path.is_file() or sha(path) != payload["sha256"]:
        raise Problem(422, "OUTRO_UPLOAD_MISSING")
    meta = dict(kind="outro", name=payload["name"], bytes=payload["bytes"], **probe(path, "outro"))
    ctx.publish(payload["asset_id"], path, payload["sha256"], meta, 1, 1, unit="files")
    return {"asset_id": payload["asset_id"]}
