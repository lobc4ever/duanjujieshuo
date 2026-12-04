"""Comprehensive tests for MULTICA-87: proxy/time-map, shots, ASR, OCR, vision protocol and event indexing."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from analysis.asr import chunk_audio_by_silence, deduplicate_overlap_segments, run_asr
from analysis.events import segment_boxes_for_interval
from analysis.media import binary, build_proxy_and_audio, run_tool
from analysis.ocr import classify_watermarks, extract_subtitles_for_episode, merge_same_line_boxes, track_subtitle_boxes
from analysis.shots import detect_shots

HTTP = build_opener(ProxyHandler({}))
FONT_PATH = Path("C:/Windows/Fonts/msyh.ttc")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_video_from_frames(path: Path, frames_bgr: list[np.ndarray], fps: int = 10, audio_wav: Path | None = None) -> None:
    tmp_raw = path.with_suffix(".raw.avi")
    h, w = frames_bgr[0].shape[:2]
    writer = cv2.VideoWriter(str(tmp_raw), cv2.VideoWriter_fourcc(*"MJPG"), float(fps), (w, h))
    try:
        for fr in frames_bgr:
            writer.write(fr)
    finally:
        writer.release()
    cmd = [binary("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp_raw)]
    if audio_wav is not None:
        cmd += ["-i", str(audio_wav), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-shortest"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
    try:
        run_tool(cmd)
    finally:
        tmp_raw.unlink(missing_ok=True)


def _draw_zh_frame(
    size: tuple[int, int],
    bg: tuple[int, int, int],
    lines: list[tuple[str, tuple[int, int], int]] | None = None,
    watermark: str | None = None,
    shapes_fn=None,
) -> np.ndarray:
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    if shapes_fn:
        shapes_fn(draw, size)
    if watermark and FONT_PATH.is_file():
        wm_font = ImageFont.truetype(str(FONT_PATH), 18)
        draw.rectangle([size[0] - 110, 12, size[0] - 12, 42], fill=(20, 20, 30))
        draw.text((size[0] - 102, 16), watermark, font=wm_font, fill=(230, 230, 240))
    for text, (x, y), fsize in (lines or []):
        font = ImageFont.truetype(str(FONT_PATH), fsize) if FONT_PATH.is_file() else ImageFont.load_default()
        # Dark outline/stroke + white text just like real short drama burned-in subtitles.
        for dx in (-2, 0, 2):
            for dy in (-2, 0, 2):
                if dx or dy:
                    draw.text((x + dx, y + dy), text, font=font, fill=(0, 0, 0))
        draw.text((x, y), text, font=font, fill=(255, 255, 255))
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def _synthesize_zh_wav(text: str, out_wav: Path) -> None:
    txt = out_wav.with_suffix(".txt")
    txt.write_text(text, encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "render" / "fixtures" / "speak.ps1"
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), str(txt), str(out_wav)],
        check=True,
    )


def test_proxy_time_map_vfr_rotated_nonzero_pts(tmp_path: Path):
    # 1) Build a real VFR + non-zero start PTS MPEG-TS clip (2s @ 10fps + 2s @ 25fps, offset +12.5s).
    seg_a = tmp_path / "a.ts"
    seg_b = tmp_path / "b.ts"
    vfr_ts = tmp_path / "vfr_offset.ts"
    run_tool([binary("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=320x180:r=10:d=2",
              "-output_ts_offset", "12.5", "-c:v", "libx264", "-preset", "ultrafast", str(seg_a)])
    run_tool([binary("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "color=blue:s=320x180:r=25:d=2",
              "-output_ts_offset", "14.5", "-c:v", "libx264", "-preset", "ultrafast", str(seg_b)])
    vfr_ts.write_bytes(seg_a.read_bytes() + seg_b.read_bytes())

    out_vfr = build_proxy_and_audio(vfr_ts, tmp_path / "px_vfr", "ep0001", "sha_vfr", max_edge=320)
    tmap = out_vfr["time_map"]
    assert tmap.first_pts_ms >= 12000
    assert tmap.is_vfr is True
    for query_ms in (0, 500, 1900, 2200, 3500):
        s_ms, s_pts, s_pts_ms = tmap.proxy_ms_to_source(query_ms)
        back_p = tmap.source_ms_to_proxy(s_ms)
        assert abs(back_p - query_ms) <= 10
        assert s_pts >= tmap.first_pts
        assert s_pts_ms >= tmap.first_pts_ms

    # 2) Build a 90-degree rotated + SAR 2:1 video and verify visible display geometry & inverse box mapping.
    upright = tmp_path / "upright.mp4"
    rotated = tmp_path / "rotated.mp4"
    run_tool([binary("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "smptebars=size=160x240:rate=10:d=2",
              "-vf", "setsar=2/1", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(upright)])
    run_tool([binary("ffmpeg"), "-v", "error", "-y", "-display_rotation:v:0", "90", "-i", str(upright), "-c", "copy", str(rotated)])

    out_rot = build_proxy_and_audio(rotated, tmp_path / "px_rot", "ep0002", "sha_rot", max_edge=320)
    rtmap = out_rot["time_map"]
    assert rtmap.rotation in (90, 270)
    # 160 * SAR(2) = 320 wide, 240 tall -> rotated 90 deg -> display width=240, height=320!
    assert rtmap.source_display_size == (240, 320)
    assert rtmap.proxy_size == (240, 320)
    rect = rtmap.proxy_box_to_source_rect(24, 256, 216, 288)
    assert rect == [0.1, 0.8, 0.8, 0.1]


def test_asr_silence_chunking_and_overlap_dedup():
    # Completely silent audio -> zero chunks, audio_silent=True (no hallucinations).
    silent = np.zeros(16000 * 3, dtype=np.float32)
    chunks, stats = chunk_audio_by_silence(silent, 16000)
    assert stats["audio_silent"] is True
    assert chunks == []

    # Speech with silence gap splits cleanly; long continuous speech splits with overlap.
    t = np.linspace(0, 1.0, 16000, dtype=np.float32)
    tone = 0.25 * np.sin(2 * np.pi * 440 * t)
    long_speech = np.concatenate([tone] * 35)
    chunks, stats = chunk_audio_by_silence(long_speech, 16000, max_chunk_ms=15000, overlap_ms=1500)
    assert stats["audio_silent"] is False
    assert len(chunks) >= 3
    assert chunks[1][0] < chunks[0][1]  # overlap preserved

    # Overlap deduplication merges duplicate Chinese utterances while preserving order.
    raw = [
        {"source_in_ms": 0, "source_out_ms": 3000, "text": "林晚秋把信递给了顾承泽", "confidence": 0.82},
        {"source_in_ms": 2600, "source_out_ms": 5400, "text": "林晚秋把信递给了顾承泽。", "confidence": 0.91},
        {"source_in_ms": 5500, "source_out_ms": 8200, "text": "沈知微推开了房门。", "confidence": 0.89},
    ]
    deduped = deduplicate_overlap_segments(raw)
    assert len(deduped) == 2
    assert deduped[0]["confidence"] == 0.91
    assert "沈知微" in deduped[1]["text"]


def test_ocr_line_merging_watermark_exclusion_and_shot_cut_reset():
    # Same-line fragments merge; stacked double-line stays 2 separate line boxes.
    dets = [
        {"rect": [0.10, 0.72, 0.30, 0.07], "text": "林晚秋说", "confidence": 0.95},
        {"rect": [0.42, 0.72, 0.35, 0.07], "text": "把信还给我", "confidence": 0.92},
        {"rect": [0.15, 0.83, 0.65, 0.07], "text": "顾承泽转身离开", "confidence": 0.96},
    ]
    merged = merge_same_line_boxes(dets)
    assert len(merged) == 2
    assert merged[0]["text"] == "林晚秋说把信还给我"
    assert merged[1]["text"] == "顾承泽转身离开"

    # Persistent top-right watermark across 2 shots is filtered out; shot cut terminates old track!
    shots = [
        {"shot_id": "ep01-s01", "source_in_ms": 0, "source_out_ms": 2000},
        {"shot_id": "ep01-s02", "source_in_ms": 2000, "source_out_ms": 4000},
    ]
    sampled = []
    for t_ms in range(100, 2000, 250):
        sampled.append({
            "shot_id": "ep01-s01", "source_ms": t_ms,
            "lines": [
                {"rect": [0.80, 0.04, 0.16, 0.06], "text": "星芒短剧", "confidence": 0.97},
                {"rect": [0.15, 0.73, 0.70, 0.07], "text": "林晚秋拿着信", "confidence": 0.95},
                {"rect": [0.18, 0.83, 0.64, 0.07], "text": "顾承泽沉默不语", "confidence": 0.94},
            ],
        })
    for t_ms in range(2100, 4000, 250):
        sampled.append({
            "shot_id": "ep01-s02", "source_ms": t_ms,
            "lines": [
                {"rect": [0.80, 0.04, 0.16, 0.06], "text": "星芒短剧", "confidence": 0.98},
                {"rect": [0.20, 0.15, 0.60, 0.07], "text": "陆沉舟回来了", "confidence": 0.96},
            ],
        })
    filtered, wms = classify_watermarks(sampled, shots)
    assert len(wms) == 1 and wms[0]["text"] == "星芒短剧"
    tracks = track_subtitle_boxes(filtered, shots, asset_id="ep0001", episode=1, sample_step_ms=250)
    assert all("星芒" not in t["text"] for t in tracks)
    s1_tracks = [t for t in tracks if t["shot_id"] == "ep01-s01"]
    s2_tracks = [t for t in tracks if t["shot_id"] == "ep01-s02"]
    assert len(s1_tracks) == 2
    assert {t["line_index"] for t in s1_tracks} == {0, 1}
    assert all(t["line_count"] == 2 and t["end_ms"] <= 2000 for t in s1_tracks)
    assert len(s2_tracks) == 1 and s2_tracks[0]["start_ms"] >= 2000
    assert s2_tracks[0]["rect"][1] < 0.25  # repositioned to upper band

    # Segment-relative boxes helper for render integration.
    rel_boxes = segment_boxes_for_interval(tracks, "ep0001", 500, 2500)
    assert len(rel_boxes) == 3
    assert all(0 <= b["start_ms"] < b["end_ms"] <= 2000 for b in rel_boxes)


@pytest.mark.skipif(not FONT_PATH.is_file(), reason="Microsoft YaHei font required")
def test_real_chinese_names_asr_ocr_and_double_line_boxes(tmp_path: Path):
    # Synthesize real Chinese speech containing 4 Chinese personal names.
    wav = tmp_path / "dialogue.wav"
    _synthesize_zh_wav("林晚秋把那封信递给了顾承泽，沈知微突然推开门说陆沉舟回来了。", wav)

    # Build 2-shot 640x360 video:
    # Shot 1 (0..5s): dark blue bg + double-line bottom subtitles + top-right watermark "星芒短剧"
    # Shot 2 (5..8s): warm amber bg + repositioned upper-center subtitle + same top-right watermark
    frames = []
    f1 = _draw_zh_frame(
        (640, 360), (20, 35, 65),
        lines=[("林晚秋把那封信递给了顾承泽", (120, 252), 28), ("沈知微突然推开门说陆沉舟回来了", (105, 296), 28)],
        watermark="星芒短剧",
    )
    f2 = _draw_zh_frame(
        (640, 360), (140, 80, 35),
        lines=[("陆沉舟留下的印章在这里", (150, 62), 28)],
        watermark="星芒短剧",
    )
    frames.extend([f1] * 50)  # 5.0s @ 10fps
    frames.extend([f2] * 30)  # 3.0s @ 10fps
    vid = tmp_path / "ep1_zh.mp4"
    _write_video_from_frames(vid, frames, fps=10, audio_wav=wav)

    media = build_proxy_and_audio(vid, tmp_path / "proxy", "ep0001", "sha_zh", max_edge=640)
    tmap = media["time_map"]
    shots, _ = detect_shots(media["proxy_path"], tmap, episode=1)
    assert len(shots) == 2

    ocr = extract_subtitles_for_episode(media["proxy_path"], shots, tmap, episode=1, sample_ms=400)
    assert len(ocr["watermarks"]) == 1
    assert "星芒" in ocr["watermarks"][0]["text"]

    s1_tracks = [t for t in ocr["tracks"] if t["shot_id"] == shots[0]["shot_id"]]
    s2_tracks = [t for t in ocr["tracks"] if t["shot_id"] == shots[1]["shot_id"]]
    assert len(s1_tracks) == 2
    assert {t["line_index"] for t in s1_tracks} == {0, 1}
    all_ocr_text = " ".join(t["text"] for t in ocr["tracks"])
    for name in ("林晚秋", "顾承泽", "沈知微", "陆沉舟"):
        assert name in all_ocr_text, f"Missing Chinese name {name} in OCR: {all_ocr_text}"
    # Verify double-line normalized y positions match bottom area (y in [0.68..0.95]) and Shot 2 moved to top (< 0.30).
    assert 0.68 <= s1_tracks[0]["rect"][1] < s1_tracks[1]["rect"][1] <= 0.90
    assert len(s2_tracks) == 1 and s2_tracks[0]["rect"][1] < 0.28
    # Verify hard shot cut termination.
    assert all(t["end_ms"] <= shots[0]["source_out_ms"] for t in s1_tracks)
    assert all(t["start_ms"] >= shots[1]["source_in_ms"] for t in s2_tracks)

    asr = run_asr(
        media["audio_path"],
        asset_id="ep0001",
        episode=1,
        source_duration_ms=tmap.source_duration_ms,
        audio_offset_ms=tmap.audio_offset_ms,
        shots=shots,
    )
    assert asr["audio_silent"] is False
    assert len(asr["segments"]) >= 1
    asr_full = "".join(s["text"] for s in asr["segments"])
    assert len(asr_full) >= 10


def test_cli_vision_protocol_full_lifecycle_and_rejections(tmp_path: Path):
    assert shutil.which("duanju"), "duanju CLI must be installed on PATH"

    # Create a 3-shot silent action sample video (no audio track -> zero ASR, pure visual action).
    def scene_1(draw, sz, step):
        # Blue room, person (circle+body) walks right toward red envelope on table
        x = 60 + step * 18
        draw.rectangle([380, 220, 560, 260], fill=(120, 80, 40))  # table
        draw.rectangle([440, 195, 500, 220], fill=(220, 35, 35))  # red envelope
        draw.ellipse([x, 120, x + 40, 160], fill=(245, 220, 190))
        draw.rectangle([x + 5, 160, x + 35, 250], fill=(50, 160, 230))

    def scene_2(draw, sz, step):
        # Warm interior close-up: envelope opens, white letter unfolds, red seal appears
        draw.rectangle([160, 130, 480, 290], fill=(210, 40, 40))
        lift = min(90, step * 10)
        draw.rectangle([200, 160 - lift, 440, 270 - lift // 2], fill=(245, 245, 235))
        if step >= 5:
            draw.ellipse([360, 190 - lift // 2, 415, 245 - lift // 2], fill=(200, 20, 20))  # red seal

    def scene_3(draw, sz, step):
        # Dark corridor: door swings open and yellow light floods in
        draw.rectangle([240, 60, 400, 310], fill=(70, 55, 45))
        gap = min(130, step * 14)
        draw.rectangle([250, 70, 250 + gap, 300], fill=(250, 230, 120))

    frames = []
    for i in range(15):
        frames.append(_draw_zh_frame((640, 360), (25, 45, 85), shapes_fn=lambda d, s, k=i: scene_1(d, s, k)))
    for i in range(15):
        frames.append(_draw_zh_frame((640, 360), (95, 65, 30), shapes_fn=lambda d, s, k=i: scene_2(d, s, k)))
    for i in range(15):
        frames.append(_draw_zh_frame((640, 360), (15, 18, 28), shapes_fn=lambda d, s, k=i: scene_3(d, s, k)))
    ep1 = tmp_path / "第1集_无对白动作.mp4"
    _write_video_from_frames(ep1, frames, fps=10, audio_wav=None)

    port = _free_port()
    state = tmp_path / "state"
    env = dict(os.environ, DUANJU_HOME=str(state), DUANJU_PORT=str(port))
    env.pop("PYTHONPATH", None)
    origin = f"http://127.0.0.1:{port}"

    def cli(*args, expected=0):
        proc = subprocess.run(["duanju", *args, "--json"], env=env, encoding="utf-8", capture_output=True, timeout=120, cwd=tmp_path)
        if proc.returncode != expected:
            raise AssertionError((args, proc.returncode, proc.stdout, proc.stderr))
        return json.loads(proc.stdout or proc.stderr)

    def write(name, data):
        f = tmp_path / name
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(f)

    def req(path, headers=None, method="GET", body=None):
        with closing(sqlite3.connect(state / "state.sqlite3")) as db:
            secret = db.execute("SELECT value FROM settings WHERE key='token'").fetchone()[0]
        h = {"Authorization": "Bearer " + secret, **(headers or {})}
        raw = None
        if body is not None:
            h["Content-Type"] = "application/json"
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return HTTP.open(Request(origin + path, data=raw, method=method, headers=h), timeout=15)

    try:
        draft_in = write("req.json", {"request_id": "silent-action-01", "source": {"files": [str(ep1)]}, "style": "悬疑"})
        receipt = cli("draft", "--input", draft_in, "--wait")
        pid = receipt["project_id"]

        # Analyze with max_frames_per_batch=4 so our 3 shots split into >= 2 batches (testing foreign-batch rejection!).
        opts = write("opts.json", {"max_frames_per_batch": 4, "enable_asr": False, "enable_ocr": False})
        an = cli("analyze", pid, "--options", opts, "--wait")
        assert an["vision_inference_requests"] == 0
        assert an["shots"] == 3
        assert an["batches"] >= 2

        # 1) Claim batch 1
        b1 = cli("vision", "next", pid)
        assert b1["state"] == "ready"
        assert b1["reclaimed"] is False and b1["claim_count"] == 1
        assert b1["vision_inference_requests"] == 0
        assert all(Path(f["path"]).is_file() for f in b1["frames"])

        # 2) Breakpoint re-claim before submit returns same batch with reclaimed=True
        b1_again = cli("vision", "next", pid)
        assert b1_again["batch_id"] == b1["batch_id"]
        assert b1_again["reclaimed"] is True and b1_again["claim_count"] == 2

        # 3) vision report retains pending batch and logs zero server vision inference
        rep = cli("vision", "report", pid, "--batch", b1["batch_id"], "--code", "VISION_INPUT_UNAVAILABLE", "--message", "temp offline")
        assert rep["retained"] is True and rep["state"] == "reported" and rep["vision_inference_requests"] == 0
        b1_resumed = cli("vision", "next", pid)
        assert b1_resumed["batch_id"] == b1["batch_id"]
        assert b1_resumed["previous_report"]["code"] == "VISION_INPUT_UNAVAILABLE"

        # 4) vision frames requests extra frames within shot 1
        sh1 = b1["shots"][0]
        extra = cli("vision", "frames", pid, "--shot", sh1["shot_id"], "--start-ms", str(sh1["source_in_ms"]), "--end-ms", str(sh1["source_out_ms"]), "--count", "2")
        assert len(extra["frames"]) == 2
        assert all(Path(f["path"]).is_file() for f in extra["frames"])

        # Peek at all frames across batches via HTTP shots endpoint to grab a foreign-batch frame_id.
        with req(f"/projects/{pid}/analysis/shots") as r:
            all_shots = json.load(r)["shots"]
        b1_shot_ids = {s["shot_id"] for s in b1["shots"]}
        foreign_frame_id = next(f["frame_id"] for s in all_shots if s["shot_id"] not in b1_shot_ids for f in s["frames"])

        # 5) Foreign-batch frame MUST be rejected (422 FOREIGN_FRAME_ID) and batch remains pending!
        bad_foreign = write("bad_foreign.json", {
            "project_id": pid,
            "batch_id": b1["batch_id"],
            "input_hash": b1["input_hash"],
            "shots": [
                {"shot_id": s["shot_id"], "status": "observed", "frame_ids": [foreign_frame_id], "observation": "非法外批帧"}
                for s in b1["shots"]
            ],
        })
        err_foreign = cli("vision", "submit", pid, "--input", bad_foreign, expected=1)
        assert err_foreign["status"] == 422 and "FOREIGN_FRAME_ID" in err_foreign["response"]

        # 6) Stale input_hash MUST be rejected (409 STALE_INPUT_HASH, exit 4)!
        bad_hash = write("bad_hash.json", {
            "project_id": pid,
            "batch_id": b1["batch_id"],
            "input_hash": "sha256:0000000000000000stale",
            "shots": [
                {"shot_id": s["shot_id"], "status": "observed", "frame_ids": s["frame_ids"][:1], "observation": "旧指纹"}
                for s in b1["shots"]
            ],
        })
        err_hash = cli("vision", "submit", pid, "--input", bad_hash, expected=4)
        assert err_hash["status"] == 409 and "STALE_INPUT_HASH" in err_hash["response"]

        # 7) Valid submit (including newly requested extra frame!)
        good_b1_payload = {
            "project_id": pid,
            "batch_id": b1["batch_id"],
            "input_hash": b1["input_hash"],
            "shots": [
                {
                    "shot_id": s["shot_id"],
                    "status": "observed",
                    "frame_ids": (s["frame_ids"][:2] + [extra["frames"][0]["frame_id"]]) if s["shot_id"] == sh1["shot_id"] else s["frame_ids"][:2],
                    "observation": "蓝衣人物从左侧走向桌上的红色信封。",
                }
                for s in b1["shots"]
            ],
        }
        good_b1 = write("good_b1.json", good_b1_payload)
        sub1 = cli("vision", "submit", pid, "--input", good_b1)
        assert sub1["state"] == "submitted" and sub1["idempotent"] is False
        assert sub1["observations"][0]["source_in_ms"] == sh1["source_in_ms"]
        assert sub1["observations"][0]["source_out_ms"] == sh1["source_out_ms"]

        # 8) Identical re-submit is idempotent (zero duplicate rows!)
        sub1_dup = cli("vision", "submit", pid, "--input", good_b1)
        assert sub1_dup["idempotent"] is True and sub1_dup["submission_hash"] == sub1["submission_hash"]
        with closing(sqlite3.connect(state / "state.sqlite3")) as db:
            obs_count = db.execute("SELECT COUNT(*) FROM vision_observations WHERE batch_id=?", (b1["batch_id"],)).fetchone()[0]
        assert obs_count == len(b1["shots"])

        # 9) Conflicting re-submit returns 409 VISION_SUBMISSION_CONFLICT (exit 4)!
        conflict_payload = json.loads(json.dumps(good_b1_payload))
        conflict_payload["shots"][0]["observation"] = "篡改后的不同描述"
        conflict_file = write("conflict_b1.json", conflict_payload)
        err_conf = cli("vision", "submit", pid, "--input", conflict_file, expected=4)
        assert err_conf["status"] == 409 and "VISION_SUBMISSION_CONFLICT" in err_conf["response"]

        # 10) Claim and submit all remaining batches until state == complete.
        while True:
            nxt = cli("vision", "next", pid)
            if nxt["state"] == "complete":
                break
            assert nxt["state"] == "ready"
            sub_file = write(f"sub_{nxt['batch_id']}.json", {
                "project_id": pid,
                "batch_id": nxt["batch_id"],
                "input_hash": nxt["input_hash"],
                "shots": [
                    {"shot_id": s["shot_id"], "status": "observed", "frame_ids": s["frame_ids"][:2], "observation": f"镜头 {s['shot_id']} 动作观察。"}
                    for s in nxt["shots"]
                ],
            })
            cli("vision", "submit", pid, "--input", sub_file)

        # 11) Verify evidence, highlights, click-to-review HTTP endpoints, and zero server vision calls.
        ev = cli("evidence", pid)
        assert ev["vision_inference_requests"] == 0
        assert len(ev["events"]) == 3
        assert len(ev["highlights"]) == 3
        first_hl = ev["highlights"][0]
        with req(first_hl["playback"]["artifact_url"], {"Range": "bytes=0-63"}) as r:
            assert r.status == 206 and len(r.read()) == 64
        with req(first_hl["playback"]["thumbnail_url"]) as r:
            assert r.status == 200 and r.read().startswith(b"\xff\xd8")

        # 12) Re-analyze with --force -> supersedes old input_hash; submitting old hash returns 409!
        an2 = cli("analyze", pid, "--options", opts, "--force", "--wait")
        assert an2["input_hash"] != an["input_hash"]
        err_old = cli("vision", "submit", pid, "--input", good_b1, expected=4)
        assert err_old["status"] == 409 and "STALE_INPUT_HASH" in err_old["response"]
    finally:
        if state.exists():
            subprocess.run(["duanju", "stop", "--json"], env=env, capture_output=True, timeout=15)


def test_vision_auto_analyze_coverage_conflicts_and_subtitle_override(tmp_path: Path):
    """Test auto-enqueue via `vision next --wait`, shot coverage/mismatch checks, uncertain conflict, and subtitle patch."""
    assert shutil.which("duanju")
    f1 = _draw_zh_frame((640, 360), (20, 40, 80), lines=[("林晚秋拿着印章", (180, 270), 28)] if FONT_PATH.is_file() else None)
    f2 = _draw_zh_frame((640, 360), (140, 50, 30), lines=[("顾承泽推门而入", (180, 270), 28)] if FONT_PATH.is_file() else None)
    ep1 = tmp_path / "第1集.mp4"
    _write_video_from_frames(ep1, [f1] * 15 + [f2] * 15, fps=10, audio_wav=None)

    port = _free_port()
    state = tmp_path / "state"
    env = dict(os.environ, DUANJU_HOME=str(state), DUANJU_PORT=str(port))
    env.pop("PYTHONPATH", None)
    origin = f"http://127.0.0.1:{port}"

    def cli(*args, expected=0):
        proc = subprocess.run(["duanju", *args, "--json"], env=env, encoding="utf-8", capture_output=True, timeout=120, cwd=tmp_path)
        if proc.returncode != expected:
            raise AssertionError((args, proc.returncode, proc.stdout, proc.stderr))
        return json.loads(proc.stdout or proc.stderr)

    def write(name, data):
        f = tmp_path / name
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(f)

    def req(path, headers=None, method="GET", body=None, auth=True):
        h = dict(headers or {})
        if auth:
            with closing(sqlite3.connect(state / "state.sqlite3")) as db:
                secret = db.execute("SELECT value FROM settings WHERE key='token'").fetchone()[0]
            h["Authorization"] = "Bearer " + secret
        raw = None
        if body is not None:
            h["Content-Type"] = "application/json"
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return HTTP.open(Request(origin + path, data=raw, method=method, headers=h), timeout=15)

    try:
        draft_in = write("req.json", {"request_id": "auto-vis-01", "source": {"files": [str(ep1)]}, "style": "悬疑"})
        rec = cli("draft", "--input", draft_in, "--wait")
        pid = rec["project_id"]

        # Calling `vision next --wait` directly after draft auto-triggers analysis and waits until ready!
        batch = cli("vision", "next", pid, "--wait")
        assert batch["state"] == "ready"
        assert len(batch["shots"]) == 2
        s1, s2 = batch["shots"][0], batch["shots"][1]

        # Incomplete batch coverage rejected (missing shot 2)
        incomplete = write("inc.json", {
            "project_id": pid, "batch_id": batch["batch_id"], "input_hash": batch["input_hash"],
            "shots": [{"shot_id": s1["shot_id"], "status": "observed", "frame_ids": s1["frame_ids"][:1], "observation": "ok"}],
        })
        err_inc = cli("vision", "submit", pid, "--input", incomplete, expected=1)
        assert err_inc["status"] == 422 and "INCOMPLETE_BATCH_COVERAGE" in err_inc["response"]

        # Frame-shot mismatch rejected (citing shot 2 frame under shot 1 inside the same batch)
        mismatch = write("mis.json", {
            "project_id": pid, "batch_id": batch["batch_id"], "input_hash": batch["input_hash"],
            "shots": [
                {"shot_id": s1["shot_id"], "status": "observed", "frame_ids": s2["frame_ids"][:1], "observation": "wrong shot frame"},
                {"shot_id": s2["shot_id"], "status": "observed", "frame_ids": s2["frame_ids"][:1], "observation": "ok"},
            ],
        })
        err_mis = cli("vision", "submit", pid, "--input", mismatch, expected=1)
        assert err_mis["status"] == 422 and "FRAME_SHOT_MISMATCH" in err_mis["response"]

        # Submit shot 1 as observed and shot 2 as uncertain -> surfaces needs_review conflict in evidence!
        sub_file = write("sub.json", {
            "project_id": pid, "batch_id": batch["batch_id"], "input_hash": batch["input_hash"],
            "shots": [
                {"shot_id": s1["shot_id"], "status": "observed", "frame_ids": s1["frame_ids"][:2], "observation": "深蓝背景画面中出现人物字幕。"},
                {"shot_id": s2["shot_id"], "status": "uncertain", "frame_ids": s2["frame_ids"][:1], "reason": "画面仅有色块，无法辨认人物表情。"},
            ],
        })
        cli("vision", "submit", pid, "--input", sub_file)
        done = cli("vision", "next", pid, "--wait")
        assert done["state"] == "complete"

        ev = cli("evidence", pid)
        assert ev["summary"]["needs_review_count"] >= 1
        assert any(any(c["type"] == "VISION_UNCERTAIN" for c in e["conflicts"]) for e in ev["events"])

        # Exchange workbench ticket cookie and verify browser session can read evidence, subtitles and frames!
        ticket = rec["workbench_url"].split("#")[1]
        ex = Request(origin + "/session", method="POST", headers={"Authorization": "Bearer " + ticket, "Origin": origin})
        with HTTP.open(ex) as res:
            cookie = res.headers["Set-Cookie"].split(";", 1)[0]
        with req(f"/projects/{pid}/analysis/evidence", {"Cookie": cookie}, auth=False) as res:
            assert json.load(res)["project_id"] == pid
        with req(f"/projects/{pid}/analysis/frames/{s1['frame_ids'][0]}", {"Cookie": cookie}, auth=False) as res:
            assert res.read().startswith(b"\xff\xd8")

        # Subtitle manual correction & clear via PATCH
        if ev["subtitle_tracks"]:
            tid = ev["subtitle_tracks"][0]["track_id"]
            with req(f"/projects/{pid}/analysis/subtitles/{tid}", method="PATCH",
                     body={"rect": [0.12, 0.70, 0.76, 0.12], "text": "人工校对字幕"}) as res:
                patched = json.load(res)
                assert patched["edited"] is True and patched["text"] == "人工校对字幕" and patched["rect"] == [0.12, 0.70, 0.76, 0.12]
            with req(f"/projects/{pid}/analysis/subtitles/{tid}", method="PATCH", body={"cleared": True}) as res:
                assert json.load(res)["cleared"] is True
    finally:
        if state.exists():
            subprocess.run(["duanju", "stop", "--json"], env=env, capture_output=True, timeout=15)

