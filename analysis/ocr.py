"""Chinese OCR (PP-OCRv4 ONNX via RapidOCR), line merging, watermark exclusion and shot-bounded subtitle box tracking."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from api.store import Problem
from .asr import normalize_zh_text, text_similarity
from .media import ProxyTimeMap


def _box_iou(a: list[float], b: list[float]) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _vert_overlap_ratio(a: list[float], b: list[float]) -> float:
    ay1, ah = a[1], a[3]
    by1, bh = b[1], b[3]
    ay2, by2 = ay1 + ah, by1 + bh
    inter = max(0.0, min(ay2, by2) - max(ay1, by1))
    denom = max(1e-6, min(ah, bh))
    return inter / denom


class RapidOCREngine:
    """Lazy thread-safe local PP-OCRv4 ONNX Chinese OCR engine."""

    _lock = threading.Lock()
    _instance: Any = None
    _version = "unknown"

    def _load(self):
        with self._lock:
            if self._instance is None:
                from importlib.metadata import PackageNotFoundError, version as pkg_version
                import rapidocr_onnxruntime  # type: ignore

                try:
                    self._version = pkg_version("rapidocr-onnxruntime")
                except PackageNotFoundError:
                    self._version = getattr(rapidocr_onnxruntime, "__version__", "unknown")
                self._instance = rapidocr_onnxruntime.RapidOCR()
            return self._instance

    def info(self) -> dict:
        return {
            "engine": "rapidocr-onnxruntime",
            "models": "PP-OCRv4 (ch_PP-OCRv4_det + ch_PP-OCRv4_rec)",
            "version": self._version,
            "device": "cpu",
        }

    def recognize(self, image_bgr: np.ndarray) -> list[dict]:
        ocr = self._load()
        res, _ = ocr(image_bgr)
        items: list[dict] = []
        for entry in res or []:
            quad, text, score = entry[0], str(entry[1]).strip(), float(entry[2])
            if not text or not quad:
                continue
            xs = [float(pt[0]) for pt in quad]
            ys = [float(pt[1]) for pt in quad]
            items.append(
                {
                    "px_box": [min(xs), min(ys), max(xs), max(ys)],
                    "text": text,
                    "confidence": round(score, 4),
                }
            )
        return items


def merge_same_line_boxes(detections: list[dict]) -> list[dict]:
    """Merge horizontally aligned OCR fragments on the same line while preserving stacked multi-line subtitles."""
    if not detections:
        return []
    ordered = sorted(detections, key=lambda d: (d["rect"][1] + d["rect"][3] / 2.0, d["rect"][0]))
    groups: list[list[dict]] = []
    for det in ordered:
        rect = det["rect"]
        cy = rect[1] + rect[3] / 2.0
        placed = False
        for grp in groups:
            ref = grp[-1]["rect"]
            ref_cy = ref[1] + ref[3] / 2.0
            avg_h = (rect[3] + ref[3]) / 2.0
            v_ov = _vert_overlap_ratio(rect, ref)
            # Same horizontal line: strong vertical overlap and close center-Y, NOT stacked vertically.
            if v_ov >= 0.45 and abs(cy - ref_cy) <= max(0.012, avg_h * 0.48):
                # Do not merge a corner watermark with a centered subtitle if there is a huge horizontal gap.
                rightmost = max(g["rect"][0] + g["rect"][2] for g in grp)
                gap = rect[0] - rightmost
                if gap <= max(0.14, avg_h * 3.0):
                    grp.append(det)
                    placed = True
                    break
        if not placed:
            groups.append([det])

    merged: list[dict] = []
    for grp in groups:
        grp.sort(key=lambda g: g["rect"][0])
        x1 = min(g["rect"][0] for g in grp)
        y1 = min(g["rect"][1] for g in grp)
        x2 = max(g["rect"][0] + g["rect"][2] for g in grp)
        y2 = max(g["rect"][1] + g["rect"][3] for g in grp)
        total_chars = sum(max(1, len(g["text"])) for g in grp)
        conf = sum(g["confidence"] * max(1, len(g["text"])) for g in grp) / max(1, total_chars)
        text = "".join(g["text"] for g in grp)
        merged.append(
            {
                "rect": [round(x1, 6), round(y1, 6), round(x2 - x1, 6), round(y2 - y1, 6)],
                "text": text,
                "confidence": round(float(conf), 4),
            }
        )
    merged.sort(key=lambda m: (m["rect"][1], m["rect"][0]))
    return merged


def _is_corner_region(rect: list[float]) -> bool:
    x, y, w, h = rect
    x2, y2 = x + w, y + h
    cx = x + w / 2.0
    # Top corners (typical station logos / watermarks) or narrow side corner tags.
    in_top_corner = y2 <= 0.24 and (x2 <= 0.38 or x >= 0.62)
    in_bottom_corner = y >= 0.86 and (x2 <= 0.28 or x >= 0.72) and w <= 0.26
    not_centered = abs(cx - 0.5) >= 0.20
    return (in_top_corner or in_bottom_corner) and not_centered


def classify_watermarks(
    sampled_frames: list[dict],
    shots: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Separate persistent corner station watermarks (台标) from subtitle detections."""
    if not sampled_frames:
        return [], []
    total_samples = len(sampled_frames)
    clusters: list[dict] = []

    for sf in sampled_frames:
        sid = sf["shot_id"]
        for line in sf["lines"]:
            rect = line["rect"]
            if not _is_corner_region(rect):
                continue
            matched = None
            for cl in clusters:
                if _box_iou(cl["rect"], rect) >= 0.45 and text_similarity(cl["text"], line["text"]) >= 0.5:
                    matched = cl
                    break
            if matched is None:
                clusters.append(
                    {
                        "rect": list(rect),
                        "text": line["text"],
                        "count": 1,
                        "shots": {sid},
                        "first_ms": sf["source_ms"],
                        "last_ms": sf["source_ms"],
                        "conf_sum": line["confidence"],
                    }
                )
            else:
                matched["count"] += 1
                matched["shots"].add(sid)
                matched["last_ms"] = max(matched["last_ms"], sf["source_ms"])
                matched["conf_sum"] += line["confidence"]

    watermark_clusters = []
    min_shots = 2 if len(shots) >= 2 else 1
    for cl in clusters:
        ratio = cl["count"] / max(1, total_samples)
        if (len(cl["shots"]) >= min_shots and ratio >= 0.45) or ratio >= 0.65:
            watermark_clusters.append(cl)

    watermarks: list[dict] = [
        {
            "role": "watermark",
            "text": cl["text"],
            "rect": [round(v, 6) for v in cl["rect"]],
            "coverage_ratio": round(cl["count"] / max(1, total_samples), 4),
            "shot_count": len(cl["shots"]),
            "confidence": round(cl["conf_sum"] / max(1, cl["count"]), 4),
            "start_ms": int(cl["first_ms"]),
            "end_ms": int(cl["last_ms"]),
        }
        for cl in watermark_clusters
    ]

    filtered_samples: list[dict] = []
    for sf in sampled_frames:
        sub_lines = []
        for line in sf["lines"]:
            is_wm = False
            if _is_corner_region(line["rect"]):
                for cl in watermark_clusters:
                    if _box_iou(cl["rect"], line["rect"]) >= 0.40 and text_similarity(cl["text"], line["text"]) >= 0.45:
                        is_wm = True
                        break
            if not is_wm:
                sub_lines.append(line)
        filtered_samples.append({**sf, "lines": sub_lines})
    return filtered_samples, watermarks


def _smooth_track_rect(rects: list[list[float]]) -> list[float]:
    """Debounced outer-safe envelope so strokes/shadows remain covered without jitter."""
    arr = np.array(rects, dtype=np.float64)
    x1 = float(np.percentile(arr[:, 0], 15))
    y1 = float(np.percentile(arr[:, 1], 15))
    x2 = float(np.percentile(arr[:, 0] + arr[:, 2], 85))
    y2 = float(np.percentile(arr[:, 1] + arr[:, 3], 85))
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(x1, min(1.0, x2))
    y2 = max(y1, min(1.0, y2))
    return [round(x1, 6), round(y1, 6), round(x2 - x1, 6), round(y2 - y1, 6)]


def _canonical_text(texts: list[tuple[str, float]]) -> str:
    # Choose the text with highest cumulative confidence weighted by occurrence.
    scores: dict[str, float] = {}
    for text, conf in texts:
        scores[text] = scores.get(text, 0.0) + conf * (1.0 + 0.02 * len(normalize_zh_text(text)))
    return max(scores.items(), key=lambda kv: kv[1])[0]


def _is_valid_subtitle_text(text: str, confidence: float, rect: list[float]) -> bool:
    """Filter out single-character geometric false positives (circles->'O', stripes->'三', doors->'H')."""
    norm = normalize_zh_text(text)
    if not norm:
        return False
    if len(norm) == 1:
        ch = norm[0]
        is_cjk = "\u4e00" <= ch <= "\u9fff"
        # Single ASCII/digit/punctuation or low-confidence single CJK glyph (e.g. '三', '中', '丫' from shapes).
        if not is_cjk:
            return False
        if ch in {"一", "二", "三", "口", "日", "目", "田", "十", "丁", "人", "入", "八", "卜", "丫", "中", "工", "王", "干", "土", "山"}:
            return False
        if confidence < 0.94 or rect[3] > 0.16:
            return False
    # Reject isolated short ASCII/numeric non-Chinese symbols unless high confidence.
    cjk_count = sum(1 for c in norm if "\u4e00" <= c <= "\u9fff")
    if cjk_count == 0 and len(norm) <= 2 and confidence < 0.92:
        return False
    return True


def track_subtitle_boxes(
    sampled_frames: list[dict],
    shots: list[dict],
    *,
    asset_id: str,
    episode: int,
    sample_step_ms: int = 250,
    low_conf_threshold: float = 0.65,
) -> list[dict]:
    """Track subtitle lines over time with jitter smoothing, position-shift splitting and hard shot-cut reset."""
    shot_map = {s["shot_id"]: s for s in shots}
    samples_by_shot: dict[str, list[dict]] = {}
    for sf in sampled_frames:
        samples_by_shot.setdefault(sf["shot_id"], []).append(sf)

    all_tracks: list[dict] = []
    track_seq = 1
    max_gap_ms = max(sample_step_ms * 2 + 60, 560)

    for shot in shots:
        sid = shot["shot_id"]
        s_in, s_out = int(shot["source_in_ms"]), int(shot["source_out_ms"])
        frames = sorted(samples_by_shot.get(sid, []), key=lambda x: x["source_ms"])
        if not frames:
            continue

        active: list[dict] = []
        finished: list[dict] = []

        def close_track(tr: dict, end_ms: int) -> None:
            tr["end_ms"] = max(tr["start_ms"] + 1, min(s_out, end_ms))
            finished.append(tr)

        for idx, sf in enumerate(frames):
            t_ms = int(sf["source_ms"])
            lines = sf["lines"]
            # Close stale tracks whose gap exceeded bridge limit before matching current lines.
            still_active: list[dict] = []
            for tr in active:
                if t_ms - tr["last_seen_ms"] > max_gap_ms:
                    close_track(tr, tr["last_seen_ms"] + sample_step_ms // 2)
                else:
                    still_active.append(tr)
            active = still_active

            used_tracks: set[int] = set()
            new_tracks: list[dict] = []
            for line in lines:
                rect = line["rect"]
                cy = rect[1] + rect[3] / 2.0
                best_ti: int | None = None
                best_score = 0.0
                for ti, tr in enumerate(active):
                    if ti in used_tracks:
                        continue
                    ref = tr["rects"][-1]
                    ref_cy = ref[1] + ref[3] / 2.0
                    max_h = max(rect[3], ref[3], 0.02)
                    # Split immediately on vertical position shift (换位).
                    if abs(cy - ref_cy) > max_h * 0.65:
                        continue
                    iou = _box_iou(ref, rect)
                    sim = text_similarity(tr["texts"][-1][0], line["text"])
                    if sim >= 0.55 and (iou >= 0.25 or abs(cy - ref_cy) <= max_h * 0.45):
                        score = sim * 0.65 + iou * 0.35
                        if score > best_score:
                            best_score = score
                            best_ti = ti
                    elif iou >= 0.68 and sim >= 0.35:
                        score = iou * 0.6 + sim * 0.4
                        if score > best_score:
                            best_score = score
                            best_ti = ti

                if best_ti is not None:
                    used_tracks.add(best_ti)
                    tr = active[best_ti]
                    tr["rects"].append(rect)
                    tr["texts"].append((line["text"], line["confidence"]))
                    tr["confs"].append(line["confidence"])
                    tr["last_seen_ms"] = t_ms
                else:
                    start_bound = max(s_in, t_ms - sample_step_ms // 2) if idx > 0 else s_in
                    new_tracks.append(
                        {
                            "start_ms": int(start_bound),
                            "first_seen_ms": t_ms,
                            "last_seen_ms": t_ms,
                            "rects": [rect],
                            "texts": [(line["text"], line["confidence"])],
                            "confs": [line["confidence"]],
                        }
                    )

            # Tracks not seen on this sample: if a different line appeared at the same y-band, close old immediately.
            next_active: list[dict] = []
            for ti, tr in enumerate(active):
                if ti in used_tracks:
                    next_active.append(tr)
                    continue
                ref = tr["rects"][-1]
                ref_cy = ref[1] + ref[3] / 2.0
                replaced = any(
                    abs((ln["rect"][1] + ln["rect"][3] / 2.0) - ref_cy) <= max(ref[3], ln["rect"][3], 0.02) * 0.6
                    for ln in lines
                )
                if replaced:
                    close_track(tr, max(tr["last_seen_ms"] + 1, t_ms - sample_step_ms // 2))
                else:
                    next_active.append(tr)
            active = next_active + new_tracks

        # Hard shot-cut termination: immediately close every active track at shot.source_out_ms!
        for tr in active:
            end_bound = s_out if (s_out - tr["last_seen_ms"]) <= sample_step_ms else tr["last_seen_ms"] + sample_step_ms // 2
            close_track(tr, end_bound)

        # Assign line_index / line_count among temporally overlapping tracks in this shot (double-line support).
        shot_tracks: list[dict] = []
        for tr in finished:
            mean_conf = float(np.mean(tr["confs"]))
            # Drop ultra-weak 1-sample flicker artifacts only if confidence is very low.
            if len(tr["rects"]) == 1 and mean_conf < 0.45:
                continue
            rect = _smooth_track_rect(tr["rects"])
            text = _canonical_text(tr["texts"])
            if not _is_valid_subtitle_text(text, mean_conf, rect):
                continue
            shot_tracks.append(
                {
                    "track_id": f"ep{episode:02d}-sub{track_seq:04d}",
                    "asset_id": asset_id,
                    "episode": episode,
                    "shot_id": sid,
                    "start_ms": int(max(s_in, tr["start_ms"])),
                    "end_ms": int(min(s_out, tr["end_ms"])),
                    "rect": rect,
                    "text": text,
                    "confidence": round(mean_conf, 4),
                    "low_confidence": mean_conf < low_conf_threshold,
                    "samples": len(tr["rects"]),
                    "line_index": 0,
                    "line_count": 1,
                    "group_id": None,
                    "edited": False,
                    "cleared": False,
                }
            )
            track_seq += 1

        # Group concurrent stacked lines (e.g., double-line subtitles) so top=0, bottom=1.
        for i, ta in enumerate(shot_tracks):
            concurrent = [
                tb
                for tb in shot_tracks
                if min(ta["end_ms"], tb["end_ms"]) - max(ta["start_ms"], tb["start_ms"]) > 0
                and abs((ta["rect"][1] + ta["rect"][3] / 2.0) - (tb["rect"][1] + tb["rect"][3] / 2.0)) < 0.25
            ]
            concurrent.sort(key=lambda item: item["rect"][1])
            ta["line_count"] = len(concurrent)
            ta["line_index"] = concurrent.index(ta)
            if len(concurrent) > 1:
                ta["group_id"] = f"{sid}-g{min(t['start_ms'] for t in concurrent)}"

        shot_tracks.sort(key=lambda t: (t["start_ms"], t["line_index"], t["rect"][1]))
        all_tracks.extend(shot_tracks)
    return all_tracks


def extract_subtitles_for_episode(
    proxy_path: Path,
    shots: list[dict],
    time_map: ProxyTimeMap,
    *,
    episode: int,
    sample_ms: int = 250,
    engine: Any | None = None,
    check_fn: Callable[[], None] | None = None,
) -> dict:
    """Sample proxy frames across every shot, run Chinese OCR, exclude watermarks and track subtitle boxes."""
    if engine is None:
        engine = RapidOCREngine()
    step = max(80, int(sample_ms))

    # Plan deterministic proxy timestamps within each shot (always including near shot start and end).
    sample_plan: list[tuple[int, dict]] = []
    for shot in shots:
        p_in, p_out = int(shot["proxy_in_ms"]), int(shot["proxy_out_ms"])
        if p_out <= p_in:
            continue
        t = p_in + min(60, max(0, (p_out - p_in) // 4))
        points: list[int] = []
        while t < p_out:
            points.append(t)
            t += step
        tail = max(p_in, p_out - min(80, max(1, (p_out - p_in) // 4)))
        if not points or tail - points[-1] >= step // 2:
            points.append(tail)
        for pt in points:
            sample_plan.append((pt, shot))
    sample_plan.sort(key=lambda x: x[0])

    if not sample_plan:
        return {"tracks": [], "watermarks": [], "sampled_frames": 0, "engine_info": engine.info()}

    # Single sequential decode pass picking the nearest frame for each planned timestamp.
    cap = cv2.VideoCapture(str(proxy_path))
    if not cap.isOpened():
        raise Problem(422, "PROXY_OPEN_FAILED", path=str(proxy_path))

    sampled_frames: list[dict] = []
    plan_pos = 0
    prev_ms = -1
    frame_idx = 0
    last_frame: np.ndarray | None = None
    last_frame_ms = 0
    try:
        while plan_pos < len(sample_plan):
            if check_fn and frame_idx % 40 == 0:
                check_fn()
            ok, frame = cap.read()
            if not ok or frame is None:
                # Evaluate remaining tail samples against last decoded frame if needed.
                if last_frame is not None:
                    while plan_pos < len(sample_plan):
                        target_ms, shot = sample_plan[plan_pos]
                        plan_pos += 1
                        s_ms, _, _ = time_map.proxy_ms_to_source(last_frame_ms)
                        s_ms = max(shot["source_in_ms"], min(max(shot["source_in_ms"], shot["source_out_ms"] - 1), s_ms))
                        raw = engine.recognize(last_frame)
                        norm_dets = [
                            {
                                "rect": time_map.proxy_box_to_source_rect(*d["px_box"]),
                                "text": d["text"],
                                "confidence": d["confidence"],
                            }
                            for d in raw
                        ]
                        sampled_frames.append(
                            {
                                "shot_id": shot["shot_id"],
                                "proxy_ms": last_frame_ms,
                                "source_ms": int(s_ms),
                                "lines": merge_same_line_boxes(norm_dets),
                            }
                        )
                break
            cur_ms = round(cap.get(cv2.CAP_PROP_POS_MSEC))
            if frame_idx > 0 and cur_ms <= prev_ms:
                cur_ms = prev_ms + max(1, round(time_map.proxy_duration_ms / max(1, frame_idx + 1)))
            prev_ms = cur_ms
            last_frame = frame
            last_frame_ms = cur_ms
            frame_idx += 1

            while plan_pos < len(sample_plan) and cur_ms >= sample_plan[plan_pos][0]:
                _, shot = sample_plan[plan_pos]
                plan_pos += 1
                s_ms, _, _ = time_map.proxy_ms_to_source(cur_ms)
                s_ms = max(shot["source_in_ms"], min(max(shot["source_in_ms"], shot["source_out_ms"] - 1), s_ms))
                raw = engine.recognize(frame)
                norm_dets = [
                    {
                        "rect": time_map.proxy_box_to_source_rect(*d["px_box"]),
                        "text": d["text"],
                        "confidence": d["confidence"],
                    }
                    for d in raw
                ]
                sampled_frames.append(
                    {
                        "shot_id": shot["shot_id"],
                        "proxy_ms": int(cur_ms),
                        "source_ms": int(s_ms),
                        "lines": merge_same_line_boxes(norm_dets),
                    }
                )
    finally:
        cap.release()

    filtered_samples, watermarks = classify_watermarks(sampled_frames, shots)
    tracks = track_subtitle_boxes(
        filtered_samples,
        shots,
        asset_id=time_map.asset_id,
        episode=episode,
        sample_step_ms=step,
    )
    return {
        "tracks": tracks,
        "watermarks": watermarks,
        "sampled_frames": len(sampled_frames),
        "engine_info": engine.info() if hasattr(engine, "info") else {"engine": "custom"},
    }
