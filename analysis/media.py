"""Proxy media generation, 16 kHz audio extraction and rational proxy-to-source time/geometry mapping."""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import shutil
import subprocess
import wave
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from api.store import Problem, encode, uid


def binary(name: str) -> str:
    if name == "ffprobe" and os.environ.get("DUANJU_FFPROBE"):
        return os.environ["DUANJU_FFPROBE"]
    if name == "ffmpeg" and os.environ.get("DUANJU_FFMPEG"):
        return os.environ["DUANJU_FFMPEG"]
    env_val = os.environ.get(name.upper())
    if env_val:
        return env_val
    found = shutil.which(name)
    if found:
        return found
    if name == "ffmpeg":
        try:
            import imageio_ffmpeg  # type: ignore

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    raise Problem(422, f"{name.upper()}_MISSING")


def run_tool(args: list[str], timeout: int = 300) -> str:
    try:
        res = subprocess.run(
            [str(a) for a in args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except OSError as exc:
        raise Problem(422, "MEDIA_TOOL_FAILED", tool=str(args[0]), message=str(exc)) from exc
    if res.returncode != 0:
        raise Problem(422, "MEDIA_TOOL_FAILED", tool=Path(args[0]).name, message=res.stderr.strip()[-2000:])
    return res.stdout


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _parse_fraction(value: str | None, default: Fraction = Fraction(1, 1)) -> Fraction:
    if not value or value in {"0/0", "0:1", "N/A"}:
        return default
    text = value.replace(":", "/")
    try:
        frac = Fraction(text)
        return frac if frac > 0 else default
    except (ValueError, ZeroDivisionError):
        return default


def _rotation_of(video: dict) -> int:
    for item in video.get("side_data_list", []):
        if "rotation" in item:
            return int(round(float(item["rotation"]))) % 360
    rot = video.get("tags", {}).get("rotate", 0)
    return int(round(float(rot))) % 360


def _display_size(video: dict) -> tuple[int, int, Fraction, int]:
    sar = _parse_fraction(video.get("sample_aspect_ratio"), Fraction(1, 1))
    rotation = _rotation_of(video)
    if rotation % 90 != 0:
        raise Problem(422, "UNSUPPORTED_ROTATION", rotation=rotation)
    raw_w = int(video["width"])
    raw_h = int(video["height"])
    disp_w = round(raw_w * sar)
    disp_h = raw_h
    if rotation % 180 != 0:
        disp_w, disp_h = disp_h, disp_w
    return max(2, disp_w), max(2, disp_h), sar, rotation


def _fit_even(width: int, height: int, max_edge: int) -> tuple[int, int]:
    longest = max(width, height)
    if longest <= max_edge:
        return max(2, width // 2 * 2), max(2, height // 2 * 2)
    scale = Fraction(max_edge, longest)
    pw = max(2, int(round(width * scale / 2)) * 2)
    ph = max(2, int(round(height * scale / 2)) * 2)
    return pw, ph


def _probe_video_pts(path: Path, video_index: int) -> list[int]:
    """Read presentation timestamps for every video frame without decoding pixels."""
    out = run_tool(
        [
            binary("ffprobe"),
            "-v",
            "error",
            "-select_streams",
            str(video_index),
            "-show_entries",
            "packet=pts,dts",
            "-of",
            "csv=p=0",
            str(path),
        ],
        timeout=180,
    )
    pts_list: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        raw = parts[0].strip() if parts else ""
        if not raw or raw == "N/A":
            raw = parts[1].strip() if len(parts) > 1 else ""
        if raw and raw != "N/A":
            try:
                pts_list.append(int(raw))
            except ValueError:
                continue
    if pts_list:
        pts_list.sort()
        return pts_list
    # Fallback to frame timestamps when packet PTS is absent.
    raw_json = json.loads(
        run_tool(
            [
                binary("ffprobe"),
                "-v",
                "error",
                "-select_streams",
                str(video_index),
                "-show_entries",
                "frame=best_effort_timestamp",
                "-of",
                "json",
                str(path),
            ],
            timeout=180,
        )
    )
    pts_list = [int(f["best_effort_timestamp"]) for f in raw_json.get("frames", []) if "best_effort_timestamp" in f]
    pts_list.sort()
    return pts_list


def probe_source_timing(path: Path) -> dict:
    """Probe full video/audio stream timing, rotation, SAR, VFR status and exact frame PTS."""
    info = json.loads(
        run_tool(
            [
                binary("ffprobe"),
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    videos = [
        s
        for s in info.get("streams", [])
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
    ]
    if not videos:
        raise Problem(422, "VIDEO_STREAM_MISSING", file=path.name)
    video = videos[0]
    audios = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    audio = audios[0] if audios else None

    tb = _parse_fraction(video.get("time_base"), Fraction(1, 90000))
    disp_w, disp_h, sar, rotation = _display_size(video)
    pts_list = _probe_video_pts(path, int(video["index"]))
    if not pts_list:
        raise Problem(422, "INVALID_VIDEO_TIMING", file=path.name)

    first_pts = pts_list[0]
    first_pts_sec = Fraction(first_pts) * tb

    # Exact duration from stream or format, respecting half-open end after last frame.
    if video.get("duration_ts") is not None and video.get("time_base"):
        duration_sec = Fraction(int(video["duration_ts"])) * tb
    elif video.get("duration"):
        duration_sec = Fraction(str(video["duration"]))
    else:
        duration_sec = Fraction(str(info["format"]["duration"]))
    duration_ms = max(1, round(duration_sec * 1000))

    # Detect VFR from inter-frame PTS deltas.
    deltas = [pts_list[i + 1] - pts_list[i] for i in range(len(pts_list) - 1) if pts_list[i + 1] > pts_list[i]]
    if len(deltas) >= 2:
        min_d, max_d = min(deltas), max(deltas)
        avg_d = sum(deltas) / len(deltas)
        is_vfr = (max_d - min_d) > max(2, round(avg_d * 0.15))
    else:
        is_vfr = False

    audio_offset_ms = 0
    if audio is not None:
        a_tb = _parse_fraction(audio.get("time_base"), Fraction(1, 48000))
        if audio.get("start_pts") is not None:
            a_start_sec = Fraction(int(audio["start_pts"])) * a_tb
        elif audio.get("start_time") is not None:
            a_start_sec = Fraction(str(audio["start_time"]))
        else:
            a_start_sec = first_pts_sec
        audio_offset_ms = round((a_start_sec - first_pts_sec) * 1000)

    return {
        "video_index": int(video["index"]),
        "audio_index": int(audio["index"]) if audio is not None else None,
        "has_audio": audio is not None,
        "time_base": [tb.numerator, tb.denominator],
        "first_pts": first_pts,
        "first_pts_ms": round(first_pts_sec * 1000),
        "audio_offset_ms": audio_offset_ms,
        "source_duration_ms": duration_ms,
        "frame_count": len(pts_list),
        "frame_pts": pts_list,
        "is_vfr": is_vfr,
        "rotation": rotation,
        "sar": [sar.numerator, sar.denominator],
        "source_coded_size": [int(video["width"]), int(video["height"])],
        "source_display_size": [disp_w, disp_h],
        "avg_frame_rate": video.get("avg_frame_rate"),
        "r_frame_rate": video.get("r_frame_rate"),
    }


def _compress_samples(raw_samples: list[list[int]]) -> list[list[int]]:
    """Keep exact piecewise-linear checkpoints so every frame maps within <= 1 ms."""
    if len(raw_samples) <= 2:
        return raw_samples
    kept = [raw_samples[0]]
    anchor_idx = 0
    for i in range(1, len(raw_samples) - 1):
        a = raw_samples[anchor_idx]
        c = raw_samples[i + 1]
        # Check whether every intermediate point between anchor and i+1 is linearly represented <= 1 ms.
        dp = c[0] - a[0]
        ds = c[1] - a[1]
        dpts = c[2] - a[2]
        bad = False
        for j in range(anchor_idx + 1, i + 1):
            b = raw_samples[j]
            if dp == 0:
                if abs(b[1] - a[1]) > 1:
                    bad = True
                    break
            else:
                frac = Fraction(b[0] - a[0], dp)
                pred_s = a[1] + frac * ds
                pred_pts = a[2] + frac * dpts
                if abs(pred_s - b[1]) > 1 or abs(pred_pts - b[2]) > max(2, abs(dpts) // 1000):
                    bad = True
                    break
        if bad:
            kept.append(raw_samples[i])
            anchor_idx = i
    kept.append(raw_samples[-1])
    return kept


@dataclass
class ProxyTimeMap:
    """Rational mapping between proxy timestamps/coordinates and original source media."""

    asset_id: str
    asset_sha256: str
    time_base: tuple[int, int]
    first_pts: int
    first_pts_ms: int
    audio_offset_ms: int
    source_duration_ms: int
    proxy_duration_ms: int
    is_vfr: bool
    rotation: int
    sar: tuple[int, int]
    source_coded_size: tuple[int, int]
    source_display_size: tuple[int, int]
    proxy_size: tuple[int, int]
    proxy_content_box: tuple[float, float, float, float]
    samples: list[list[int]]  # [[proxy_ms, source_rel_ms, source_pts], ...]

    @property
    def tb(self) -> Fraction:
        return Fraction(self.time_base[0], self.time_base[1])

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "asset_id": self.asset_id,
            "asset_sha256": self.asset_sha256,
            "time_base": list(self.time_base),
            "first_pts": self.first_pts,
            "first_pts_ms": self.first_pts_ms,
            "audio_offset_ms": self.audio_offset_ms,
            "source_duration_ms": self.source_duration_ms,
            "proxy_duration_ms": self.proxy_duration_ms,
            "is_vfr": self.is_vfr,
            "rotation": self.rotation,
            "sar": list(self.sar),
            "source_coded_size": list(self.source_coded_size),
            "source_display_size": list(self.source_display_size),
            "proxy_size": list(self.proxy_size),
            "proxy_content_box": list(self.proxy_content_box),
            "samples": self.samples,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ProxyTimeMap":
        return cls(
            asset_id=data["asset_id"],
            asset_sha256=data["asset_sha256"],
            time_base=(int(data["time_base"][0]), int(data["time_base"][1])),
            first_pts=int(data["first_pts"]),
            first_pts_ms=int(data["first_pts_ms"]),
            audio_offset_ms=int(data.get("audio_offset_ms", 0)),
            source_duration_ms=int(data["source_duration_ms"]),
            proxy_duration_ms=int(data["proxy_duration_ms"]),
            is_vfr=bool(data["is_vfr"]),
            rotation=int(data["rotation"]),
            sar=(int(data["sar"][0]), int(data["sar"][1])),
            source_coded_size=(int(data["source_coded_size"][0]), int(data["source_coded_size"][1])),
            source_display_size=(int(data["source_display_size"][0]), int(data["source_display_size"][1])),
            proxy_size=(int(data["proxy_size"][0]), int(data["proxy_size"][1])),
            proxy_content_box=tuple(float(v) for v in data.get("proxy_content_box", [0.0, 0.0, 1.0, 1.0])),
            samples=[[int(x) for x in row] for row in data["samples"]],
        )

    def proxy_ms_to_source(self, proxy_ms: int | float) -> tuple[int, int, int]:
        """Map proxy relative ms -> (source_rel_ms, source_pts, source_pts_ms)."""
        p_val = Fraction(round(proxy_ms * 1000), 1000)
        if not self.samples:
            rel = max(0, min(self.source_duration_ms, round(p_val)))
            pts = self.first_pts + round(Fraction(rel, 1000) / self.tb)
            return rel, pts, round(Fraction(pts) * self.tb * 1000)
        p_keys = [s[0] for s in self.samples]
        if p_val <= p_keys[0]:
            rel = max(0, min(self.source_duration_ms, self.samples[0][1]))
            pts = self.samples[0][2]
            return rel, pts, round(Fraction(pts) * self.tb * 1000)
        if p_val >= p_keys[-1]:
            if p_val >= self.proxy_duration_ms:
                rel = self.source_duration_ms
                pts = self.first_pts + round(Fraction(rel, 1000) / self.tb)
                return rel, pts, round(Fraction(pts) * self.tb * 1000)
            extra = p_val - p_keys[-1]
            rel = min(self.source_duration_ms, round(self.samples[-1][1] + extra))
            pts = self.samples[-1][2] + round(Fraction(extra, 1000) / self.tb)
            return rel, pts, round(Fraction(pts) * self.tb * 1000)
        idx = bisect.bisect_right(p_keys, p_val) - 1
        a = self.samples[idx]
        b = self.samples[idx + 1]
        if b[0] == a[0]:
            rel = a[1]
            pts = a[2]
        else:
            alpha = (p_val - a[0]) / Fraction(b[0] - a[0])
            rel = round(a[1] + alpha * (b[1] - a[1]))
            pts = round(a[2] + alpha * (b[2] - a[2]))
        rel = max(0, min(self.source_duration_ms, rel))
        return rel, pts, round(Fraction(pts) * self.tb * 1000)

    def source_ms_to_proxy(self, source_rel_ms: int | float) -> int:
        """Map source relative ms -> proxy ms."""
        s_val = Fraction(round(source_rel_ms * 1000), 1000)
        if not self.samples:
            return max(0, min(self.proxy_duration_ms, round(s_val)))
        s_keys = [s[1] for s in self.samples]
        if s_val <= s_keys[0]:
            return max(0, self.samples[0][0])
        if s_val >= s_keys[-1]:
            extra = s_val - s_keys[-1]
            return min(self.proxy_duration_ms, round(self.samples[-1][0] + extra))
        idx = bisect.bisect_right(s_keys, s_val) - 1
        a = self.samples[idx]
        b = self.samples[idx + 1]
        if b[1] == a[1]:
            return a[0]
        alpha = (s_val - a[1]) / Fraction(b[1] - a[1])
        return max(0, min(self.proxy_duration_ms, round(a[0] + alpha * (b[0] - a[0]))))

    def source_ms_to_pts(self, source_rel_ms: int | float) -> int:
        """Map source relative ms -> exact stream PTS integer."""
        proxy_ms = self.source_ms_to_proxy(source_rel_ms)
        _, pts, _ = self.proxy_ms_to_source(proxy_ms)
        if source_rel_ms >= self.source_duration_ms:
            return self.first_pts + round(Fraction(self.source_duration_ms, 1000) / self.tb)
        return pts

    def proxy_box_to_source_rect(self, px1: float, py1: float, px2: float, py2: float) -> list[float]:
        """Map proxy pixel bbox -> normalized [x, y, w, h] on rotation+SAR-corrected visible source."""
        pw, ph = self.proxy_size
        cx, cy, cw, ch = self.proxy_content_box
        nx1 = (px1 / pw - cx) / cw
        ny1 = (py1 / ph - cy) / ch
        nx2 = (px2 / pw - cx) / cw
        ny2 = (py2 / ph - cy) / ch
        nx1 = max(0.0, min(1.0, nx1))
        ny1 = max(0.0, min(1.0, ny1))
        nx2 = max(nx1, min(1.0, nx2))
        ny2 = max(ny1, min(1.0, ny2))
        return [round(nx1, 6), round(ny1, 6), round(nx2 - nx1, 6), round(ny2 - ny1, 6)]

    def source_rect_to_display_px(self, rect: list[float]) -> tuple[int, int, int, int]:
        dw, dh = self.source_display_size
        x, y, w, h = rect
        return round(x * dw), round(y * dh), round((x + w) * dw), round((y + h) * dh)


def _analyze_wav_energy(wav_path: Path) -> dict:
    """Measure audio RMS and silence ratio to prevent Whisper hallucinations on silent clips."""
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    if not frames or rate <= 0:
        return {"duration_ms": 0, "rms": 0.0, "peak": 0.0, "rms_db": -120.0, "audio_silent": True}
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    duration_ms = round(len(samples) * 1000 / rate)
    rms = float(np.sqrt(np.mean(samples * samples)))
    peak = float(np.max(np.abs(samples)))
    rms_db = 20.0 * math.log10(max(rms, 1e-6))
    # Compute percentage of 50ms windows above speech floor.
    win = max(1, int(rate * 0.05))
    trimmed = samples[: (len(samples) // win) * win]
    if len(trimmed):
        win_rms = np.sqrt(np.mean(trimmed.reshape(-1, win) ** 2, axis=1))
        active_ratio = float(np.mean(win_rms >= 0.008))
    else:
        active_ratio = 0.0
    audio_silent = peak < 0.015 or (rms < 0.0025 and active_ratio < 0.02)
    return {
        "duration_ms": duration_ms,
        "rms": round(rms, 6),
        "peak": round(peak, 6),
        "rms_db": round(rms_db, 2),
        "active_ratio": round(active_ratio, 4),
        "audio_silent": audio_silent,
    }


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uid()[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def build_proxy_and_audio(
    source_path: Path,
    out_dir: Path,
    asset_id: str,
    asset_sha256: str,
    *,
    max_edge: int = 640,
    check_fn: Callable[[], None] | None = None,
) -> dict:
    """Build rotation/SAR-corrected analysis proxy, 16 kHz mono WAV and exact ProxyTimeMap."""
    out_dir.mkdir(parents=True, exist_ok=True)
    proxy_path = out_dir / "proxy.mp4"
    audio_path = out_dir / "audio_16k.wav"
    map_path = out_dir / "time_map.json"
    manifest_path = out_dir / "proxy_meta.json"

    # Reuse validated proxy if already built for the exact source fingerprint and max_edge.
    if manifest_path.is_file() and map_path.is_file() and proxy_path.is_file():
        try:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                prev.get("asset_sha256") == asset_sha256
                and prev.get("max_edge") == max_edge
                and prev.get("proxy_sha256") == sha256_file(proxy_path)
                and (not prev.get("has_audio") or (audio_path.is_file() and prev.get("audio_sha256") == sha256_file(audio_path)))
            ):
                tmap = ProxyTimeMap.from_dict(json.loads(map_path.read_text(encoding="utf-8")))
                return {
                    "proxy_path": proxy_path,
                    "audio_path": audio_path if prev.get("has_audio") else None,
                    "time_map": tmap,
                    "time_map_path": map_path,
                    "audio_stats": prev["audio_stats"],
                    "reused": True,
                }
        except Exception:
            pass

    if check_fn:
        check_fn()
    timing = probe_source_timing(source_path)
    disp_w, disp_h = timing["source_display_size"]
    proxy_w, proxy_h = _fit_even(disp_w, disp_h, max_edge)

    # Encode autorotated, SAR-corrected, no-letterbox passthrough proxy preserving every frame timestamp.
    tmp_proxy = out_dir / f".proxy.{uid()[:8]}.mp4"
    try:
        if check_fn:
            check_fn()
        run_tool(
            [
                binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source_path),
                "-map",
                f"0:{timing['video_index']}",
                "-an",
                "-vf",
                f"scale={proxy_w}:{proxy_h},setsar=1,format=yuv420p,setpts=PTS-STARTPTS",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "26",
                "-threads:v",
                "4",
                "-movflags",
                "+faststart",
                str(tmp_proxy),
            ],
            timeout=600,
        )
        os.replace(tmp_proxy, proxy_path)
    finally:
        tmp_proxy.unlink(missing_ok=True)

    if check_fn:
        check_fn()

    # Probe exact proxy frame timestamps and zip 1-to-1 with source PTS.
    pinfo = json.loads(
        run_tool(
            [
                binary("ffprobe"),
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(proxy_path),
            ]
        )
    )
    pvideo = next(s for s in pinfo["streams"] if s["codec_type"] == "video")
    ptb = _parse_fraction(pvideo.get("time_base"), Fraction(1, 1000))
    p_pts = _probe_video_pts(proxy_path, int(pvideo["index"]))
    p_first = p_pts[0] if p_pts else 0
    if pvideo.get("duration_ts") is not None:
        proxy_dur_ms = max(1, round(Fraction(int(pvideo["duration_ts"])) * ptb * 1000))
    else:
        proxy_dur_ms = max(1, round(Fraction(str(pvideo.get("duration") or pinfo["format"]["duration"])) * 1000))

    src_tb = Fraction(timing["time_base"][0], timing["time_base"][1])
    src_first = timing["first_pts"]
    src_pts = timing["frame_pts"]
    pair_count = min(len(p_pts), len(src_pts))
    raw_samples: list[list[int]] = []
    for i in range(pair_count):
        pm = round(Fraction(p_pts[i] - p_first) * ptb * 1000)
        sm = round(Fraction(src_pts[i] - src_first) * src_tb * 1000)
        raw_samples.append([max(0, pm), max(0, sm), int(src_pts[i])])
    if not raw_samples:
        raw_samples = [[0, 0, src_first]]
    samples = _compress_samples(raw_samples)

    tmap = ProxyTimeMap(
        asset_id=asset_id,
        asset_sha256=asset_sha256,
        time_base=(timing["time_base"][0], timing["time_base"][1]),
        first_pts=src_first,
        first_pts_ms=timing["first_pts_ms"],
        audio_offset_ms=timing["audio_offset_ms"],
        source_duration_ms=timing["source_duration_ms"],
        proxy_duration_ms=proxy_dur_ms,
        is_vfr=timing["is_vfr"],
        rotation=timing["rotation"],
        sar=(timing["sar"][0], timing["sar"][1]),
        source_coded_size=(timing["source_coded_size"][0], timing["source_coded_size"][1]),
        source_display_size=(disp_w, disp_h),
        proxy_size=(int(pvideo["width"]), int(pvideo["height"])),
        proxy_content_box=(0.0, 0.0, 1.0, 1.0),
        samples=samples,
    )
    _atomic_write_json(map_path, tmap.to_dict())

    # Extract 16 kHz mono WAV when source contains audio.
    has_audio = timing["has_audio"]
    audio_stats = {"duration_ms": 0, "rms": 0.0, "peak": 0.0, "rms_db": -120.0, "active_ratio": 0.0, "audio_silent": True}
    audio_sha = None
    if has_audio:
        tmp_wav = out_dir / f".audio.{uid()[:8]}.wav"
        try:
            if check_fn:
                check_fn()
            run_tool(
                [
                    binary("ffmpeg"),
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source_path),
                    "-map",
                    f"0:{timing['audio_index']}",
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "pcm_s16le",
                    str(tmp_wav),
                ],
                timeout=300,
            )
            os.replace(tmp_wav, audio_path)
            audio_stats = _analyze_wav_energy(audio_path)
            audio_sha = sha256_file(audio_path)
        finally:
            tmp_wav.unlink(missing_ok=True)
    else:
        audio_path.unlink(missing_ok=True)

    proxy_sha = sha256_file(proxy_path)
    _atomic_write_json(
        manifest_path,
        {
            "asset_id": asset_id,
            "asset_sha256": asset_sha256,
            "max_edge": max_edge,
            "proxy_sha256": proxy_sha,
            "has_audio": has_audio,
            "audio_sha256": audio_sha,
            "audio_stats": audio_stats,
        },
    )
    return {
        "proxy_path": proxy_path,
        "audio_path": audio_path if has_audio else None,
        "time_map": tmap,
        "time_map_path": map_path,
        "audio_stats": audio_stats,
        "reused": False,
    }


def save_jpeg_atomic(image_bgr: np.ndarray, out_path: Path, quality: int = 88) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".jpg", image_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise RuntimeError(f"Failed to encode JPEG: {out_path.name}")
    data = buf.tobytes()
    tmp = out_path.with_name(f".{out_path.name}.{uid()[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)
    h, w = image_bgr.shape[:2]
    return {"width": int(w), "height": int(h), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def extract_frame_at_ms(proxy_path: Path, proxy_ms: int, out_path: Path, quality: int = 88) -> dict:
    """Extract a single JPEG frame from proxy video at proxy_ms, falling back to nearest readable frame."""
    cap = cv2.VideoCapture(str(proxy_path))
    if not cap.isOpened():
        raise Problem(422, "PROXY_OPEN_FAILED", path=str(proxy_path))
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0, int(proxy_ms)))
        ok, frame = cap.read()
        actual_ms = round(cap.get(cv2.CAP_PROP_POS_MSEC)) if ok else proxy_ms
        if not ok or frame is None:
            # Clamp to last frame if seek hit EOF.
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, total - 1))
                ok, frame = cap.read()
                actual_ms = round(cap.get(cv2.CAP_PROP_POS_MSEC)) if ok else proxy_ms
        if not ok or frame is None:
            raise Problem(422, "FRAME_EXTRACT_FAILED", proxy_ms=proxy_ms)
        meta = save_jpeg_atomic(frame, out_path, quality=quality)
        meta["actual_proxy_ms"] = max(0, int(actual_ms))
        return meta
    finally:
        cap.release()
