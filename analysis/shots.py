"""Shot boundary segmentation, keyframe extraction (start/mid/end + motion peaks) and batch planning."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from api.store import Problem
from .media import ProxyTimeMap, extract_frame_at_ms, save_jpeg_atomic


def _frame_features(bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    small = cv2.resize(bgr, (160, 90), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=1.0, beta=0.0, norm_type=cv2.NORM_L1)
    luma = float(np.mean(gray))
    return gray.astype(np.float32), hist.flatten(), luma


def _hist_distance(h1: np.ndarray, h2: np.ndarray) -> float:
    return float(0.5 * np.sum(np.abs(h1 - h2)))


def _scan_proxy_metrics(
    proxy_path: Path,
    time_map: ProxyTimeMap,
    *,
    check_fn: Callable[[], None] | None = None,
) -> list[dict]:
    """Single linear decode pass collecting per-frame timestamp, cut score and motion energy."""
    cap = cv2.VideoCapture(str(proxy_path))
    if not cap.isOpened():
        raise Problem(422, "PROXY_OPEN_FAILED", path=str(proxy_path))
    rows: list[dict] = []
    prev_gray: np.ndarray | None = None
    prev_hist: np.ndarray | None = None
    prev_luma: float | None = None
    idx = 0
    try:
        while True:
            if check_fn and idx % 60 == 0:
                check_fn()
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            pos_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
            # Some containers return 0 on the final frame; estimate monotonically from frame index when needed.
            if idx == 0:
                proxy_ms = max(0, round(pos_ms))
            else:
                prev_ms = rows[-1]["proxy_ms"]
                cand = round(pos_ms)
                proxy_ms = cand if cand > prev_ms else prev_ms + max(1, round(time_map.proxy_duration_ms / max(1, idx + 1)))
            gray, hist, luma = _frame_features(frame)
            if prev_gray is None:
                hist_d, pix_d, luma_d = 0.0, 0.0, 0.0
            else:
                hist_d = _hist_distance(prev_hist, hist)
                pix_d = float(np.mean(np.abs(gray - prev_gray)))
                luma_d = abs(luma - (prev_luma or 0.0))
            rows.append(
                {
                    "index": idx,
                    "proxy_ms": min(proxy_ms, max(0, time_map.proxy_duration_ms - 1)),
                    "hist_diff": hist_d,
                    "pix_diff": pix_d,
                    "luma": luma,
                    "luma_diff": luma_d,
                }
            )
            prev_gray, prev_hist, prev_luma = gray, hist, luma
            idx += 1
    finally:
        cap.release()
    return rows


def detect_shots(
    proxy_path: Path,
    time_map: ProxyTimeMap,
    *,
    episode: int = 1,
    min_shot_ms: int = 500,
    hist_threshold: float = 0.36,
    diff_threshold: float = 20.0,
    check_fn: Callable[[], None] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Detect shot boundaries and return (shots, per_frame_metrics)."""
    metrics = _scan_proxy_metrics(proxy_path, time_map, check_fn=check_fn)
    if not metrics:
        raise Problem(422, "EMPTY_PROXY_VIDEO", asset_id=time_map.asset_id)

    cut_indices = [0]
    cut_confs: dict[int, float] = {0: 1.0}
    n = len(metrics)

    # Adaptive local baseline helps separate hard cuts from smooth camera/object motion.
    pix_arr = np.array([m["pix_diff"] for m in metrics], dtype=np.float32)
    hist_arr = np.array([m["hist_diff"] for m in metrics], dtype=np.float32)

    last_cut_ms = metrics[0]["proxy_ms"]
    in_dark_dip = False
    dark_dip_min_idx: int | None = None
    dark_dip_min_luma = 255.0

    for i in range(1, n):
        m = metrics[i]
        lo = max(1, i - 15)
        hi = min(n, i + 16)
        local_pix = float(np.median(pix_arr[lo:hi])) if hi > lo else 0.0
        local_hist = float(np.median(hist_arr[lo:hi])) if hi > lo else 0.0

        h_score = m["hist_diff"]
        p_score = m["pix_diff"]
        hard_cut = (
            (h_score >= hist_threshold and p_score >= diff_threshold * 0.75)
            or (p_score >= max(diff_threshold * 1.45, local_pix * 3.8 + 14.0) and h_score >= max(0.22, local_hist * 2.5))
            or (h_score >= 0.55 and p_score >= 12.0)
        )

        # Fade-to-black dip detection.
        if m["luma"] < 14.0:
            if not in_dark_dip:
                in_dark_dip = True
                dark_dip_min_idx = i
                dark_dip_min_luma = m["luma"]
            elif m["luma"] < dark_dip_min_luma:
                dark_dip_min_idx = i
                dark_dip_min_luma = m["luma"]
        elif in_dark_dip:
            in_dark_dip = False
            if dark_dip_min_idx is not None and m["luma"] >= 26.0:
                dip_ms = metrics[dark_dip_min_idx]["proxy_ms"]
                if dip_ms - last_cut_ms >= min_shot_ms and (time_map.proxy_duration_ms - dip_ms) >= min_shot_ms:
                    cut_indices.append(dark_dip_min_idx)
                    cut_confs[dark_dip_min_idx] = 0.85
                    last_cut_ms = dip_ms
            dark_dip_min_idx = None

        if hard_cut:
            cur_ms = m["proxy_ms"]
            if cur_ms - last_cut_ms >= min_shot_ms and (time_map.proxy_duration_ms - cur_ms) >= min_shot_ms:
                cut_indices.append(i)
                conf = min(1.0, max(h_score / max(hist_threshold, 1e-3), p_score / max(diff_threshold * 1.5, 1e-3)) * 0.65)
                cut_confs[i] = round(float(conf), 4)
                last_cut_ms = cur_ms

    cut_indices = sorted(set(cut_indices))
    shots: list[dict] = []
    for shot_num, start_idx in enumerate(cut_indices, 1):
        end_idx = cut_indices[shot_num] if shot_num < len(cut_indices) else n
        p_in = metrics[start_idx]["proxy_ms"] if shot_num > 1 else 0
        p_out = metrics[end_idx]["proxy_ms"] if end_idx < n else time_map.proxy_duration_ms

        s_in_ms, s_in_pts, _ = time_map.proxy_ms_to_source(p_in)
        if end_idx >= n:
            s_out_ms = time_map.source_duration_ms
            s_out_pts = time_map.source_ms_to_pts(s_out_ms)
        else:
            s_out_ms, s_out_pts, _ = time_map.proxy_ms_to_source(p_out)

        if s_out_ms <= s_in_ms:
            s_out_ms = min(time_map.source_duration_ms, s_in_ms + 1)
            s_out_pts = time_map.source_ms_to_pts(s_out_ms)

        seg_metrics = metrics[start_idx:end_idx]
        inner_pix = [x["pix_diff"] for x in seg_metrics[1:]] if len(seg_metrics) > 1 else [0.0]
        shots.append(
            {
                "shot_id": f"ep{episode:02d}-s{shot_num:02d}",
                "asset_id": time_map.asset_id,
                "episode": episode,
                "shot_index": shot_num,
                "start_frame_idx": start_idx,
                "end_frame_idx": end_idx,
                "proxy_in_ms": int(p_in),
                "proxy_out_ms": int(p_out),
                "source_in_ms": int(s_in_ms),
                "source_out_ms": int(s_out_ms),
                "source_in_pts": int(s_in_pts),
                "source_out_pts": int(s_out_pts),
                "duration_ms": int(s_out_ms - s_in_ms),
                "motion_avg": round(float(np.mean(inner_pix)), 3),
                "motion_peak": round(float(np.max(inner_pix)), 3),
                "cut_confidence": float(cut_confs.get(start_idx, 1.0)),
            }
        )
    return shots, metrics


def _choose_shot_frame_indices(
    shot: dict,
    metrics: list[dict],
    *,
    motion_peak_threshold: float = 8.0,
    min_extra_gap_ms: int = 450,
    max_frames_per_shot: int = 6,
) -> list[tuple[int, str]]:
    """Select ordered (frame_idx, role) covering start, mid, end plus motion peaks."""
    s_idx = shot["start_frame_idx"]
    e_idx = shot["end_frame_idx"]
    count = e_idx - s_idx
    if count <= 0:
        return []
    if count == 1:
        return [(s_idx, "start")]
    if count == 2:
        return [(s_idx, "start"), (e_idx - 1, "end")]

    inset = min(max(1, count // 10), max(1, count // 4))
    start_pick = min(e_idx - 1, s_idx + inset)
    end_pick = max(start_pick, e_idx - 1 - inset)
    mid_pick = (s_idx + e_idx - 1) // 2

    picked: dict[int, str] = {start_pick: "start"}
    if shot["duration_ms"] >= 400 and mid_pick != start_pick and mid_pick != end_pick:
        picked[mid_pick] = "mid"
    if end_pick != start_pick:
        picked[end_pick] = "end"

    # Supplement frames at sudden motion spikes inside the shot.
    budget = max(0, max_frames_per_shot - len(picked))
    if budget > 0 and count >= 5:
        inner = metrics[s_idx + 1 : e_idx - 1]
        if inner:
            med = float(np.median([x["pix_diff"] for x in inner]))
            thresh = max(motion_peak_threshold, med * 2.1 + 3.0)
            candidates = sorted(
                [x for x in inner if x["pix_diff"] >= thresh or x["hist_diff"] >= 0.14],
                key=lambda x: (x["pix_diff"] + x["hist_diff"] * 40.0),
                reverse=True,
            )
            for cand in candidates:
                if budget <= 0:
                    break
                c_idx = cand["index"]
                c_ms = cand["proxy_ms"]
                if c_idx in picked:
                    continue
                if any(abs(c_ms - metrics[p]["proxy_ms"]) < min_extra_gap_ms for p in picked):
                    continue
                picked[c_idx] = "motion_peak"
                budget -= 1

    return sorted(picked.items(), key=lambda item: item[0])


def select_and_extract_keyframes(
    proxy_path: Path,
    shots: list[dict],
    metrics: list[dict],
    time_map: ProxyTimeMap,
    frames_dir: Path,
    *,
    episode: int,
    motion_peak_threshold: float = 8.0,
    min_extra_gap_ms: int = 450,
    max_frames_per_shot: int = 6,
    jpeg_quality: int = 88,
    check_fn: Callable[[], None] | None = None,
) -> list[dict]:
    """Extract all selected shot keyframes in a single linear pass over proxy_path."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    plan_by_idx: dict[int, list[tuple[dict, str]]] = {}
    ordered_requests: list[tuple[int, dict, str]] = []
    for shot in shots:
        picks = _choose_shot_frame_indices(
            shot,
            metrics,
            motion_peak_threshold=motion_peak_threshold,
            min_extra_gap_ms=min_extra_gap_ms,
            max_frames_per_shot=max_frames_per_shot,
        )
        for frame_idx, role in picks:
            plan_by_idx.setdefault(frame_idx, []).append((shot, role))
            ordered_requests.append((frame_idx, shot, role))

    if not ordered_requests:
        return []

    target_indices = set(plan_by_idx.keys())
    captured: dict[int, np.ndarray] = {}
    cap = cv2.VideoCapture(str(proxy_path))
    if not cap.isOpened():
        raise Problem(422, "PROXY_OPEN_FAILED", path=str(proxy_path))
    try:
        idx = 0
        max_idx = max(target_indices)
        while idx <= max_idx:
            if check_fn and idx % 60 == 0:
                check_fn()
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            if idx in target_indices:
                captured[idx] = frame.copy()
            idx += 1
    finally:
        cap.release()

    extracted: list[dict] = []
    seq = 1
    for frame_idx, shot, role in ordered_requests:
        img = captured.get(frame_idx)
        if img is None:
            continue
        frame_id = f"ep{episode:02d}-f{seq:04d}"
        seq += 1
        out_path = frames_dir / f"{frame_id}.jpg"
        meta = save_jpeg_atomic(img, out_path, quality=jpeg_quality)
        p_ms = metrics[frame_idx]["proxy_ms"]
        s_ms, s_pts, s_pts_ms = time_map.proxy_ms_to_source(p_ms)
        # Keep frame timestamp strictly within its shot bounds [in, out).
        s_ms = max(shot["source_in_ms"], min(max(shot["source_in_ms"], shot["source_out_ms"] - 1), s_ms))
        extracted.append(
            {
                "frame_id": frame_id,
                "shot_id": shot["shot_id"],
                "asset_id": time_map.asset_id,
                "asset_sha256": time_map.asset_sha256,
                "episode": episode,
                "proxy_ms": int(p_ms),
                "source_ms": int(s_ms),
                "source_pts": int(s_pts),
                "source_pts_ms": int(s_pts_ms),
                "role": role,
                "width": meta["width"],
                "height": meta["height"],
                "sha256": meta["sha256"],
                "bytes": meta["bytes"],
                "file_path": out_path,
                "extra": False,
            }
        )
    return extracted


def extract_extra_frames(
    proxy_path: Path,
    shot: dict,
    time_map: ProxyTimeMap,
    frames_dir: Path,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    count: int = 4,
    interval_ms: int | None = None,
    existing_seq_start: int = 1,
    jpeg_quality: int = 88,
) -> list[dict]:
    """Extract additional frames inside a shot's source time range for `vision frames`."""
    s_in = shot["source_in_ms"]
    s_out = shot["source_out_ms"]
    req_start = s_in if start_ms is None else int(start_ms)
    req_end = s_out if end_ms is None else int(end_ms)
    if req_start < s_in or req_end > s_out or req_start >= req_end:
        raise Problem(
            422,
            "INVALID_FRAME_RANGE",
            shot_id=shot["shot_id"],
            shot_source_in_ms=s_in,
            shot_source_out_ms=s_out,
            requested_start_ms=req_start,
            requested_end_ms=req_end,
        )

    if interval_ms is not None:
        if interval_ms < 50:
            raise Problem(422, "INVALID_INTERVAL_MS", interval_ms=interval_ms)
        timestamps = list(range(req_start, req_end, int(interval_ms)))[:12]
    else:
        n = max(1, min(12, int(count)))
        if n == 1:
            timestamps = [(req_start + req_end) // 2]
        else:
            span = max(1, req_end - req_start - 1)
            timestamps = [req_start + round(span * i / (n - 1)) for i in range(n)]

    # Deduplicate while preserving order.
    dedup_ts: list[int] = []
    for ts in timestamps:
        clamped = max(s_in, min(max(s_in, s_out - 1), ts))
        if not dedup_ts or clamped != dedup_ts[-1]:
            dedup_ts.append(clamped)

    frames_dir.mkdir(parents=True, exist_ok=True)
    episode = int(shot["episode"])
    results: list[dict] = []
    for offset, target_s_ms in enumerate(dedup_ts):
        seq = existing_seq_start + offset
        frame_id = f"ep{episode:02d}-fx{seq:04d}"
        out_path = frames_dir / f"{frame_id}.jpg"
        proxy_ms = time_map.source_ms_to_proxy(target_s_ms)
        meta = extract_frame_at_ms(proxy_path, proxy_ms, out_path, quality=jpeg_quality)
        actual_p_ms = meta["actual_proxy_ms"]
        mapped_s_ms, mapped_s_pts, mapped_s_pts_ms = time_map.proxy_ms_to_source(actual_p_ms)
        mapped_s_ms = max(s_in, min(max(s_in, s_out - 1), mapped_s_ms))
        results.append(
            {
                "frame_id": frame_id,
                "shot_id": shot["shot_id"],
                "asset_id": time_map.asset_id,
                "asset_sha256": time_map.asset_sha256,
                "episode": episode,
                "proxy_ms": int(actual_p_ms),
                "source_ms": int(mapped_s_ms),
                "source_pts": int(mapped_s_pts),
                "source_pts_ms": int(mapped_s_pts_ms),
                "role": "extra",
                "width": meta["width"],
                "height": meta["height"],
                "sha256": meta["sha256"],
                "bytes": meta["bytes"],
                "file_path": out_path,
                "extra": True,
            }
        )
    return results


def plan_vision_batches(
    episode: int,
    asset_id: str,
    asset_sha256: str,
    shots: list[dict],
    frames: list[dict],
    *,
    max_frames_per_batch: int = 12,
) -> list[dict]:
    """Group episode shots into caller-sized batches without splitting a shot across batches."""
    limit = max(1, int(max_frames_per_batch))
    frames_by_shot: dict[str, list[dict]] = {}
    for f in frames:
        frames_by_shot.setdefault(f["shot_id"], []).append(f)

    batches: list[dict] = []
    cur_shots: list[str] = []
    cur_frames: list[str] = []
    batch_num = 1

    for shot in shots:
        sid = shot["shot_id"]
        s_frames = [f["frame_id"] for f in frames_by_shot.get(sid, [])]
        if cur_shots and (len(cur_frames) + len(s_frames) > limit):
            batches.append(
                {
                    "batch_id": f"ep{episode:02d}-b{batch_num:02d}",
                    "episode": episode,
                    "asset_id": asset_id,
                    "asset_sha256": asset_sha256,
                    "shot_ids": cur_shots,
                    "frame_ids": cur_frames,
                }
            )
            batch_num += 1
            cur_shots = []
            cur_frames = []
        cur_shots.append(sid)
        cur_frames.extend(s_frames)

    if cur_shots:
        batches.append(
            {
                "batch_id": f"ep{episode:02d}-b{batch_num:02d}",
                "episode": episode,
                "asset_id": asset_id,
                "asset_sha256": asset_sha256,
                "shot_ids": cur_shots,
                "frame_ids": cur_frames,
            }
        )
    return batches
