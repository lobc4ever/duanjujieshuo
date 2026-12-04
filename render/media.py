"""Local CPU FFmpeg tools. All generated filter/script filenames are ASCII and relative."""
import hashlib
import json
import os
import subprocess
from fractions import Fraction
from pathlib import Path


class RenderError(ValueError):
    pass


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def execute(command, cwd=None):
    try:
        result = subprocess.run([str(arg) for arg in command], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding="utf-8", errors="replace")
    except OSError as error:
        raise RenderError(f"Cannot run {command[0]}: {error}") from error
    if result.returncode:
        raise RenderError(f"{Path(command[0]).name}: {result.stderr.strip()[-3000:]}")
    return result.stdout


def binary(name):
    if name == "ffprobe" and os.getenv("DUANJU_FFPROBE"):
        return os.environ["DUANJU_FFPROBE"]
    return os.getenv(name.upper()) or name


def ffmpeg(args, cwd=None):
    execute([binary("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-y", "-filter_complex_threads", "2", *args], cwd)


def probe(path):
    return json.loads(execute([binary("ffprobe"), "-v", "error", "-show_streams",
                               "-show_format", "-of", "json", path]))


def stream(info, kind):
    return next((s for s in info["streams"] if s["codec_type"] == kind
                 and not s.get("disposition", {}).get("attached_pic")), None)


def duration_ms(info, kind):
    s = stream(info, kind)
    if not s:
        raise RenderError(f"Missing {kind} stream")
    if s.get("duration_ts") is not None and s.get("time_base"):
        return round(1000 * int(s["duration_ts"]) * Fraction(s["time_base"]))
    return round(1000 * Fraction(s.get("duration") or info["format"]["duration"]))


def aspect(info):
    video = stream(info, "video")
    if not video:
        raise RenderError("Missing video stream")
    sar = video.get("sample_aspect_ratio") or "1:1"
    sar = Fraction(sar.replace(":", "/")) if sar not in ("0:1", "N/A") else 1
    width, height = video["width"] * sar, video["height"]
    rotation = next((s["rotation"] for s in video.get("side_data_list", [])
                     if "rotation" in s), int(video.get("tags", {}).get("rotate", 0)))
    if rotation % 90:
        raise RenderError(f"Unsupported non-right-angle rotation {rotation}")
    return (height, width) if rotation % 180 else (width, height)


def fit(dimensions, maximum):
    scale = min(Fraction(limit, size) for limit, size in zip(maximum, dimensions))
    return tuple(max(2, 2 * round(size * scale / 2)) for size in dimensions)


def seconds(ms):
    return f"{ms / 1000:.6f}"


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
