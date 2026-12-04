"""Immutable snapshot -> verified MP4, narration SRT and editable project-relative draft."""
import hashlib
import json
import tempfile
from fractions import Fraction
from pathlib import Path

from .media import binary, digest, execute, ffmpeg, probe, stream, write_json
from .mix import duck_graph, music_bed, music_gain
from .picture import render_cut
from .timeline import Timeline, final_ms, require, srt

COMPILER_VERSION = "1.1.0"


def check_movie(plan, path, preview=False):
    info = probe(path)
    video, audio = stream(info, "video"), stream(info, "audio")
    require(video and audio and video["codec_name"] == "h264" and audio["codec_name"] == "aac",
            "Missing H.264/AAC streams")
    require(Fraction(video["avg_frame_rate"]) == plan.fps and
            (video["width"], video["height"]) == plan.size, "Wrong frame rate or canvas")
    duration = Fraction(info["format"]["duration"])
    minimum = Fraction(1, plan.fps) if preview else 120
    require(minimum <= duration <= 480,
            f"Measured MP4 outside {minimum}..480 s: {float(duration)}")
    tolerance = Fraction(1, plan.fps)
    target = Fraction(plan.joined, 1100)
    ends = []
    for s in (video, audio):
        start = int(s["start_pts"]) * Fraction(s["time_base"])
        end = start + int(s["duration_ts"]) * Fraction(s["time_base"])
        require(abs(start) <= tolerance and abs(end - target) <= tolerance,
                f"{s['codec_type']} {float(start):.6f}..{float(end):.6f} expected end {float(target):.6f}")
        ends.append(end)
    require(abs(ends[0] - ends[1]) <= tolerance and abs(duration-target) <= tolerance,
            "A/V tail differs by more than one frame")
    if plan.cues:
        require(final_ms(plan.cues[-1][1]) <= duration * 1000, "Final SRT cue extends past MP4")
    return dict(body_ms=plan.body, outro_ms=plan.joined-plan.body, measured_duration_ms=round(duration*1000),
                video_end_ms=round(ends[0]*1000), audio_end_ms=round(ends[1]*1000),
                fps=plan.fps, width=plan.size[0], height=plan.size[1], narration_cues=len(plan.cues))


def encode(plan, work, target):
    entries = []
    for i, cut in enumerate(plan.cuts):
        name = render_cut(plan, cut, i, work)
        entries.extend([f"file {name}", f"duration {cut.frames/plan.fps:.9f}"])
    (work / "cuts.txt").write_text("\n".join(entries) + "\n", encoding="ascii")
    inputs = ["-f", "concat", "-safe", "1", "-i", "cuts.txt"]
    graph = []
    dry = "0:a:0"
    gain = None
    if plan.music and music_bed(plan, work):
        gain = music_gain(plan, work)
        inputs += ["-i", "bed.wav"]
        graph += [duck_graph(plan), f"[duck]volume={gain:.5f}dB[music]",
                  "[0:a:0][music]amix=inputs=2:normalize=0:duration=first[mix]"]
        dry = "mix"
    # Fix encoder quantization against the same rational output endpoints. Silence after
    # the mix lets atempo flush its last overlap window on an exact upper-bound export.
    samples = round(Fraction(plan.joined * 48000, 1100))
    frames = round(Fraction(plan.joined * plan.fps, 1100))
    graph += [f"[{dry}]alimiter=limit=0.97:level=0:latency=1,apad=pad_dur=0.1,"
              f"atempo=1.10,apad,atrim=end_sample={samples},asetpts=N/SR/TB[a]",
              f"[0:v]settb=AVTB,setpts=(PTS-STARTPTS)*10/11,fps={plan.fps},"
              f"tpad=stop_mode=clone:stop_duration=0.1,trim=end_frame={frames}[v]"]
    ffmpeg([*inputs, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads:v", "4", "-preset", "veryfast",
            "-crf", "18", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-movflags", "+faststart", "-map_metadata", "-1", target], work)
    return gain


def load_result(folder, key, plan, preview):
    draft = json.loads((folder / "draft.json").read_text(encoding="utf-8"))
    release = draft.pop("release")
    require(draft == plan.draft and release["input_hash"] == key, "Published draft differs from snapshot")
    for name in ("movie.mp4", "narration.srt"):
        require(digest(folder / name) == release["sha256"][name], f"Damaged published {name}")
    require((folder/"narration.srt").read_bytes() == srt(plan).encode("utf-8"), "Published cues differ")
    qc = check_movie(plan, folder/"movie.mp4", preview)
    require(qc == release["qc"], "Published QC differs from media")
    return dict(revision=plan.rev, mp4=str(folder/"movie.mp4"), srt=str(folder/"narration.srt"),
                draft_json=str(folder/"draft.json"), bgm_applied_gain_db=release["bgm_applied_gain_db"], **qc)


def render_snapshot(snapshot, *, project_root, output_root, revision, preview=False, publish_to=None):
    """Accept a decoded v1 dict. Return only after all three files are ready for indexing."""
    plan = Timeline(snapshot, project_root, revision, preview)
    build = execute([binary("ffmpeg"), "-version"]).splitlines()[0]
    identity = dict(snapshot=plan.draft, preview=preview, compiler=COMPILER_VERSION, ffmpeg=build)
    key = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()
    folder = Path(output_root).resolve() / str(revision) / (("preview-" if preview else "export-") + key)
    if publish_to is not None:
        folder = Path(publish_to).resolve()
        folder.relative_to(Path(output_root).resolve() / str(revision))
    parent = folder.parent
    parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        return load_result(folder, key, plan, preview)
    # Same volume for atomic rename; keep FFmpeg scratch paths short on Windows.
    with tempfile.TemporaryDirectory(dir=output_root, prefix=".working-") as tmp:
        work = Path(tmp)
        bundle = work / "bundle"
        bundle.mkdir()
        movie = bundle / "movie.mp4"
        gain = encode(plan, work, movie)
        qc = check_movie(plan, movie, preview)
        (bundle/"narration.srt").write_bytes(srt(plan).encode("utf-8"))
        for name, path in plan.paths.items():
            require(digest(path) == plan.draft["assets"][name]["sha256"], f"Asset changed during render: {name}")
        release = dict(input_hash=key, preview=preview, compiler=COMPILER_VERSION, ffmpeg=build, qc=qc,
                       bgm_applied_gain_db=gain, sha256={n: digest(bundle/n) for n in ("movie.mp4", "narration.srt")})
        write_json(bundle/"draft.json", dict(plan.draft, release=release))
        try:
            bundle.rename(folder)
        except OSError:
            if not folder.is_dir():
                raise
    return load_result(folder, key, plan, preview)
