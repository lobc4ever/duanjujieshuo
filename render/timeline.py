"""The sole mapping from source cuts to joined time, output frames and SRT time."""
import copy
import math
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .media import RenderError, aspect, digest, duration_ms, fit, probe, stream


def require(condition, message):
    if not condition:
        raise RenderError(message)


def integer(value, label, low=0, high=None):
    require(type(value) is int and value >= low and (high is None or value <= high),
            f"Invalid {label}: {value!r}")
    return value


def number(value, label, low, high):
    require(type(value) in (int, float) and math.isfinite(value) and low <= value <= high,
            f"Invalid {label}: {value!r}")
    return value


def interval(item, limit, label):
    start = integer(item["start_ms"], label, high=limit)
    stop = integer(item["end_ms"], label, low=start + 1, high=limit)
    return start, stop


def final_ms(joined):
    return round(Fraction(joined * 10, 11))


def frame_at(ms, fps):
    return round(Fraction(ms * fps, 1000))


@dataclass
class Cut:
    id: str
    item: dict
    asset: str
    source_in: int
    start: int
    length: int
    frames: int
    mode: str


class Timeline:
    def __init__(self, raw, root, expected_rev, preview=False):
        self.draft = d = copy.deepcopy(raw)
        d.pop("release", None)
        require(d["schema_version"] == 1, "Unsupported schema_version")
        self.rev = integer(d["revision"], "revision", 1)
        require(self.rev == expected_rev, f"Requested revision {expected_rev}, snapshot is {self.rev}")
        self.root = Path(root).resolve()
        self.paths, self.info = {}, {}
        self.cuts, self.cues = [], []
        self.config = cfg = d.setdefault("render", {})
        self.fps = integer(cfg.setdefault("fps", 25), "fps", 10, 60)
        edge = integer(cfg.setdefault("max_edge", 1920), "max_edge", 64, 4096)
        if preview:
            edge = min(edge, integer(cfg.get("preview_edge", 640), "preview_edge", 64, 4096))
        self.expansion = number(cfg.setdefault("box_expansion", 0.15), "box_expansion", 0, 1)
        self.font = cfg.setdefault("font", "Microsoft YaHei")
        require(isinstance(self.font, str) and re.fullmatch(r"[\w .-]{1,80}", self.font), "Invalid font")
        self.joined = 0
        first = self.asset(d["canvas_asset_id"], "canvas_asset_id", "video")
        dimensions = aspect(first)
        edge = min(edge, max(dimensions))
        self.size = fit(dimensions, (edge, edge))
        require(isinstance(d["segments"], list) and d["segments"], "Empty storyboard")
        used = set()
        for item in d["segments"]:
            sid = item["segment_id"]
            require(isinstance(sid, str) and sid and sid not in used, f"Duplicate or invalid segment {sid}")
            used.add(sid)
            mode = item["mode"]
            require(mode in ("original", "narration"), f"{sid}: unknown mode")
            cut = self.cut(item, sid, mode)
            if mode == "narration":
                voice = self.asset(item["voice_asset_id"], sid, "audio")
                length = duration_ms(voice, "audio")
                require(length <= cut.length + 1, f"{sid}: voice exceeds picture by {length-cut.length} ms")
                number(item.get("voice_gain_db", 0), sid, -90, 30)
                number(item.get("source_gain_db", -30), sid, -90, 12)
                require(item.get("cues"), f"{sid}: missing sentence cues")
                previous = 0
                for cue in item["cues"]:
                    a, b = interval(cue, cut.length, sid)
                    require(a >= previous and isinstance(cue["text"], str) and cue["text"].strip(),
                            f"{sid}: overlapping or empty cue")
                    require(not re.search(r"[\x00-\x08\x0b-\x1f]", cue["text"]), f"{sid}: invalid cue text")
                    require(final_ms(cut.start + b) > final_ms(cut.start + a), f"{sid}: cue below SRT resolution")
                    previous = b
                    self.cues.append((cut.start + a, cut.start + b, cue["text"]))
                for box in item.get("boxes", []):
                    interval(box, cut.length, sid)
                    x, y, w, h = (number(n, sid, 0, 1) for n in box["rect"])
                    require(w > 0 and h > 0 and x + w <= 1.000001 and y + h <= 1.000001,
                            f"{sid}: invalid normalized box")
        self.body = self.joined
        outro = d.get("outro")
        if outro:
            require(outro.get("audio", "keep") in ("keep", "mute"), "Invalid outro audio policy")
            self.cut(outro, "outro", "outro")
        minimum = math.ceil(1100 / self.fps) if preview else 132000
        if not minimum <= self.joined <= 528000:
            change = max(minimum - self.joined, self.joined - 528000)
            raise RenderError(f"Joined {self.joined} ms outside {minimum}..528000; adjust {change} ms "
                              f"across {', '.join(c.id for c in self.cuts)}")
        self.music = d.get("bgm")
        if self.music:
            m = self.music
            length = duration_ms(self.asset(m["asset_id"], "bgm", "audio"), "audio")
            loop_start = integer(m.get("loop_start_ms", 0), "bgm.loop_start_ms", high=length-1)
            # The browser audition can differ from source metadata by an encoder frame.
            loop_end = min(length, integer(m.get("loop_end_ms", length), "bgm.loop_end_ms", low=loop_start+1))
            self.music_loop = loop_start, loop_end
            integer(m.setdefault("offset_ms", loop_start), "bgm.offset_ms", low=loop_start, high=loop_end-1)
            integer(m.setdefault("fade_in_ms", 350), "fade_in_ms")
            integer(m.setdefault("fade_out_ms", 600), "fade_out_ms")
            integer(m.setdefault("crossfade_ms", 100), "crossfade_ms", high=5000)
            number(m.setdefault("gain_db", 0), "bgm.gain_db", -90, 30)
            number(m.setdefault("duck_ratio", 2), "duck_ratio", 1, 20)
            number(m.setdefault("duck_threshold", 0.125), "duck_threshold", 0.001, 1)
            require(type(m.setdefault("auto_level", True)) is bool, "Invalid auto_level")
            default = next((c.start for c in self.cuts if c.mode == "narration"), self.body)
            self.music_start = integer(m.setdefault("start_ms", default), "bgm.start_ms", high=self.body)

    def asset(self, key, owner, kind):
        if key not in self.info:
            require(key in self.draft["assets"], f"{owner}: unknown asset {key}")
            entry = self.draft["assets"][key]
            rel = Path(entry["path"])
            require(not rel.is_absolute() and not rel.drive, f"{owner}/{key}: project-relative path required")
            path = (self.root / rel).resolve()
            require(path.is_relative_to(self.root) and path.is_file(), f"{owner}/{key}: missing {rel}")
            fingerprint = digest(path)
            require(entry.get("sha256", fingerprint) == fingerprint, f"{owner}/{key}: changed fingerprint")
            entry["sha256"] = fingerprint
            self.paths[key] = path
            self.info[key] = probe(path)
        require(stream(self.info[key], kind), f"{owner}/{key}: missing {kind} stream")
        return self.info[key]

    def cut(self, item, sid, mode):
        key = item["asset_id"]
        limit = duration_ms(self.asset(key, sid, "video"), "video")
        a = integer(item.get("source_in_ms", 0), sid, high=limit)
        b = integer(item.get("source_out_ms", limit), sid, low=a + 1, high=limit)
        length = b - a
        # Quantize cumulative endpoints once. Rounding individual durations accumulates drift.
        frames = frame_at(self.joined + length, self.fps) - frame_at(self.joined, self.fps)
        require(frames > 0, f"{sid}: shorter than one output frame")
        cut = Cut(sid, item, key, a, self.joined, length, frames, mode)
        self.cuts.append(cut)
        self.joined += length
        return cut


def srt_stamp(ms):
    s, ms = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def srt(timeline):
    return "".join(f"{i}\n{srt_stamp(final_ms(a))} --> {srt_stamp(final_ms(b))}\n"
                   + "\n".join(line for line in text.splitlines() if line.strip()) + "\n\n"
                   for i, (a, b, text) in enumerate(timeline.cues, 1))
