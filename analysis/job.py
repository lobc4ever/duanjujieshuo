"""Worker job handler for local multi-episode video analysis (zero server-side vision inference)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from api.store import Problem, encode, event, tx
from .asr import FasterWhisperEngine, run_asr
from .media import build_proxy_and_audio, sha256_file
from .ocr import RapidOCREngine, extract_subtitles_for_episode
from .shots import detect_shots, plan_vision_batches, select_and_extract_keyframes
from .vision import current_source_assets, log_audit, rebuild_events_in_tx


def _rss_mb() -> float:
    try:
        import psutil  # type: ignore

        proc = psutil.Process(os.getpid())
        rss = proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                rss += child.memory_info().rss
            except Exception:
                pass
        return round(rss / (1024 * 1024), 2)
    except Exception:
        return 0.0


def _dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


class _DisabledASREngine:
    def info(self) -> dict:
        return {"engine": "disabled"}

    def transcribe_chunk(self, audio_f32, chunk_start_ms: int) -> list[dict]:
        return []


class _DisabledOCREngine:
    def info(self) -> dict:
        return {"engine": "disabled"}

    def recognize(self, image_bgr) -> list[dict]:
        return []


def analyze_job(ctx, payload: dict) -> dict:
    """Entry point for `duanju.jobs.v1` `analyze` jobs. Never invokes any server-side vision model."""
    analysis_id = payload["analysis_id"]
    input_hash = payload["input_hash"]
    options = dict(payload.get("options") or {})

    proxy_max_edge = int(options.get("proxy_max_edge", 640))
    min_shot_ms = int(options.get("min_shot_ms", 500))
    max_frames_per_shot = int(options.get("max_frames_per_shot", 6))
    max_frames_per_batch = int(options.get("max_frames_per_batch", 12))
    ocr_sample_ms = int(options.get("ocr_sample_ms", 250))
    asr_model = str(options.get("asr_model", os.environ.get("DUANJU_ASR_MODEL", "small")))
    asr_enabled = bool(options.get("enable_asr", True))
    ocr_enabled = bool(options.get("enable_ocr", True))

    t_total_start = time.perf_counter()
    peak_rss_mb = _rss_mb()

    def track_rss() -> None:
        nonlocal peak_rss_mb
        peak_rss_mb = max(peak_rss_mb, _rss_mb())

    with tx(True) as db:
        ctx.guard(db)
        sources = current_source_assets(db, ctx.project_id)
        if not sources:
            raise Problem(422, "NO_SOURCE_ASSETS")
        db.execute("UPDATE analyses SET state='running', updated_at=? WHERE id=?", (time.time(), analysis_id))
        # Reset partial per-analysis rows if this job was reclaimed after a crash (keeping submitted observations safe).
        submitted_count = db.execute(
            "SELECT COUNT(*) FROM vision_batches WHERE analysis_id=? AND state='submitted'",
            (analysis_id,),
        ).fetchone()[0]
        if submitted_count == 0:
            for tbl in ("analysis_shots", "analysis_frames", "vision_batches", "analysis_asr", "analysis_subtitles", "analysis_watermarks"):
                db.execute(f"DELETE FROM {tbl} WHERE analysis_id=?", (analysis_id,))

    asr_engine = FasterWhisperEngine(model_name=asr_model) if asr_enabled else _DisabledASREngine()
    ocr_engine = RapidOCREngine() if ocr_enabled else _DisabledOCREngine()

    analysis_root = ctx.root / "analysis"
    proxies_root = analysis_root / "proxies"
    frames_root = analysis_root / "frames"

    stage_seconds = {"proxy_audio": 0.0, "shots_keyframes": 0.0, "asr": 0.0, "ocr": 0.0, "events": 0.0}
    total_source_duration_ms = 0
    total_shots = 0
    total_frames = 0
    total_batches = 0
    total_asr = 0
    total_subtitles = 0
    episode_reports: list[dict] = []

    try:
        for ep_idx, asset in enumerate(sources, 1):
            ctx.check()
            aid = asset["id"]
            ep = int(asset.get("episode", ep_idx))
            src_path = ctx.root / asset["path"]
            if not src_path.is_file() or sha256_file(src_path) != asset["sha256"]:
                raise Problem(422, "SOURCE_FILE_DAMAGED", asset_id=aid)

            # 1. Proxy + 16 kHz mono audio + rational ProxyTimeMap
            t0 = time.perf_counter()
            ep_proxy_dir = proxies_root / aid
            media_out = build_proxy_and_audio(
                src_path,
                ep_proxy_dir,
                aid,
                asset["sha256"],
                max_edge=proxy_max_edge,
                check_fn=ctx.check,
            )
            t_proxy = time.perf_counter() - t0
            stage_seconds["proxy_audio"] += t_proxy
            track_rss()

            tmap = media_out["time_map"]
            proxy_path = media_out["proxy_path"]
            audio_path = media_out["audio_path"]
            total_source_duration_ms += tmap.source_duration_ms

            # 2. Shot boundary detection + keyframe extraction + vision batch planning
            t0 = time.perf_counter()
            shots, frame_metrics = detect_shots(
                proxy_path,
                tmap,
                episode=ep,
                min_shot_ms=min_shot_ms,
                check_fn=ctx.check,
            )
            ep_frames_dir = frames_root / aid
            frames = select_and_extract_keyframes(
                proxy_path,
                shots,
                frame_metrics,
                tmap,
                ep_frames_dir,
                episode=ep,
                max_frames_per_shot=max_frames_per_shot,
                check_fn=ctx.check,
            )
            batches = plan_vision_batches(
                ep,
                aid,
                asset["sha256"],
                shots,
                frames,
                max_frames_per_batch=max_frames_per_batch,
            )
            t_shots = time.perf_counter() - t0
            stage_seconds["shots_keyframes"] += t_shots
            track_rss()

            # Map shot_id -> batch_id
            shot_to_batch: dict[str, str] = {}
            for b in batches:
                for sid in b["shot_ids"]:
                    shot_to_batch[sid] = b["batch_id"]

            # Persist shots, frames and vision batches immediately so caller can start `vision next` per episode!
            with tx(True) as db:
                ctx.guard(db)
                for sh in shots:
                    meta = {
                        "duration_ms": sh["duration_ms"],
                        "cut_confidence": sh["cut_confidence"],
                        "rotation": tmap.rotation,
                        "is_vfr": tmap.is_vfr,
                        "time_base": list(tmap.time_base),
                        "first_pts": tmap.first_pts,
                    }
                    db.execute(
                        """INSERT OR REPLACE INTO analysis_shots(
                               analysis_id, shot_id, project, asset_id, episode, shot_index,
                               source_in_ms, source_out_ms, source_in_pts, source_out_pts,
                               proxy_in_ms, proxy_out_ms, motion_avg, motion_peak, meta)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            analysis_id,
                            sh["shot_id"],
                            ctx.project_id,
                            aid,
                            ep,
                            sh["shot_index"],
                            sh["source_in_ms"],
                            sh["source_out_ms"],
                            sh["source_in_pts"],
                            sh["source_out_pts"],
                            sh["proxy_in_ms"],
                            sh["proxy_out_ms"],
                            sh["motion_avg"],
                            sh["motion_peak"],
                            encode(meta),
                        ),
                    )
                for f in frames:
                    rel = f["file_path"].resolve().relative_to(ctx.root.resolve()).as_posix()
                    db.execute(
                        """INSERT OR REPLACE INTO analysis_frames(
                               analysis_id, frame_id, project, batch_id, shot_id, asset_id,
                               asset_sha256, episode, proxy_ms, source_ms, source_pts, role,
                               relative_path, sha256, width, height, extra)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                        (
                            analysis_id,
                            f["frame_id"],
                            ctx.project_id,
                            shot_to_batch[f["shot_id"]],
                            f["shot_id"],
                            aid,
                            asset["sha256"],
                            ep,
                            f["proxy_ms"],
                            f["source_ms"],
                            f["source_pts"],
                            f["role"],
                            rel,
                            f["sha256"],
                            f["width"],
                            f["height"],
                        ),
                    )
                for order_idx, b in enumerate(batches, 1):
                    existing_b = db.execute(
                        "SELECT state FROM vision_batches WHERE analysis_id=? AND batch_id=?",
                        (analysis_id, b["batch_id"]),
                    ).fetchone()
                    if existing_b and existing_b["state"] == "submitted":
                        continue
                    db.execute(
                        """INSERT OR REPLACE INTO vision_batches(
                               analysis_id, batch_id, project, input_hash, asset_id, asset_sha256,
                               episode, batch_order, shot_ids, state, claim_count)
                           VALUES(?,?,?,?,?,?,?,?,?, 'pending', 0)""",
                        (
                            analysis_id,
                            b["batch_id"],
                            ctx.project_id,
                            input_hash,
                            aid,
                            asset["sha256"],
                            ep,
                            order_idx,
                            encode(b["shot_ids"]),
                        ),
                    )
                event(
                    db,
                    ctx.project_id,
                    "analyze",
                    "episode_frames_ready",
                    analysis_id=analysis_id,
                    job_id=ctx.job_id,
                    episode=ep,
                    asset_id=aid,
                    shots=len(shots),
                    frames=len(frames),
                    batches=len(batches),
                    completed=ep_idx,
                    total=len(sources),
                    unit="episodes",
                )

            # 3. Chinese ASR (silence-chunked faster-whisper, skipping silent audio cleanly)
            t0 = time.perf_counter()
            asr_res = run_asr(
                audio_path,
                asset_id=aid,
                episode=ep,
                source_duration_ms=tmap.source_duration_ms,
                audio_offset_ms=tmap.audio_offset_ms,
                shots=shots,
                engine=asr_engine,
                check_fn=ctx.check,
            )
            t_asr = time.perf_counter() - t0
            stage_seconds["asr"] += t_asr
            track_rss()

            # 4. Chinese OCR + Watermark filtering + Subtitle box tracking
            t0 = time.perf_counter()
            ocr_res = extract_subtitles_for_episode(
                proxy_path,
                shots,
                tmap,
                episode=ep,
                sample_ms=ocr_sample_ms,
                engine=ocr_engine,
                check_fn=ctx.check,
            )
            t_ocr = time.perf_counter() - t0
            stage_seconds["ocr"] += t_ocr
            track_rss()

            with tx(True) as db:
                ctx.guard(db)
                for seg in asr_res["segments"]:
                    db.execute(
                        """INSERT OR REPLACE INTO analysis_asr(
                               analysis_id, asr_id, project, asset_id, episode,
                               source_in_ms, source_out_ms, text, confidence, shot_ids, meta)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            analysis_id,
                            seg["asr_id"],
                            ctx.project_id,
                            aid,
                            ep,
                            seg["source_in_ms"],
                            seg["source_out_ms"],
                            seg["text"],
                            seg["confidence"],
                            encode(seg["shot_ids"]),
                            encode({"no_speech_prob": seg.get("no_speech_prob", 0.0)}),
                        ),
                    )
                for tr in ocr_res["tracks"]:
                    db.execute(
                        """INSERT OR REPLACE INTO analysis_subtitles(
                               analysis_id, track_id, project, asset_id, episode, shot_id,
                               start_ms, end_ms, rect, text, confidence, low_confidence,
                               line_index, line_count, group_id, samples, edited, cleared)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0)""",
                        (
                            analysis_id,
                            tr["track_id"],
                            ctx.project_id,
                            aid,
                            ep,
                            tr["shot_id"],
                            tr["start_ms"],
                            tr["end_ms"],
                            encode(tr["rect"]),
                            tr["text"],
                            tr["confidence"],
                            int(bool(tr["low_confidence"])),
                            int(tr["line_index"]),
                            int(tr["line_count"]),
                            tr["group_id"],
                            int(tr["samples"]),
                        ),
                    )
                for wm_idx, wm in enumerate(ocr_res["watermarks"], 1):
                    db.execute(
                        "INSERT OR REPLACE INTO analysis_watermarks(id, analysis_id, project, asset_id, episode, body) VALUES(?,?,?,?,?,?)",
                        (f"{analysis_id}-{aid}-wm{wm_idx}", analysis_id, ctx.project_id, aid, ep, encode(wm)),
                    )

            total_shots += len(shots)
            total_frames += len(frames)
            total_batches += len(batches)
            total_asr += len(asr_res["segments"])
            total_subtitles += len(ocr_res["tracks"])
            episode_reports.append(
                {
                    "asset_id": aid,
                    "episode": ep,
                    "source_duration_ms": tmap.source_duration_ms,
                    "is_vfr": tmap.is_vfr,
                    "rotation": tmap.rotation,
                    "first_pts": tmap.first_pts,
                    "proxy_size": list(tmap.proxy_size),
                    "shots": len(shots),
                    "frames": len(frames),
                    "batches": len(batches),
                    "asr_segments": len(asr_res["segments"]),
                    "audio_silent": asr_res["audio_silent"],
                    "subtitle_tracks": len(ocr_res["tracks"]),
                    "watermarks": len(ocr_res["watermarks"]),
                    "seconds": {
                        "proxy_audio": round(t_proxy, 3),
                        "shots_keyframes": round(t_shots, 3),
                        "asr": round(t_asr, 3),
                        "ocr": round(t_ocr, 3),
                    },
                }
            )

        # 5. Build initial cross-modal event index and publish analysis manifest artifact.
        t0 = time.perf_counter()
        with tx(True) as db:
            ctx.guard(db)
            bundle = rebuild_events_in_tx(db, ctx.project_id, analysis_id)
        stage_seconds["events"] = time.perf_counter() - t0
        track_rss()

        total_elapsed = time.perf_counter() - t_total_start
        source_minutes = max(1e-6, total_source_duration_ms / 60000.0)
        proxy_mb = round(_dir_bytes(proxies_root) / (1024 * 1024), 3)
        frames_mb = round(_dir_bytes(frames_root) / (1024 * 1024), 3)

        metrics = {
            "total_seconds": round(total_elapsed, 3),
            "source_duration_ms": total_source_duration_ms,
            "seconds_per_video_minute": round(total_elapsed / source_minutes, 3),
            "stage_seconds": {k: round(v, 3) for k, v in stage_seconds.items()},
            "peak_rss_mb": peak_rss_mb,
            "proxy_disk_mb": proxy_mb,
            "frames_disk_mb": frames_mb,
            "total_analysis_disk_mb": round(proxy_mb + frames_mb, 3),
            "asr_engine": asr_engine.info(),
            "ocr_engine": ocr_engine.info(),
            "vision_inference_requests": 0,
            "episodes": episode_reports,
        }

        manifest_path = analysis_root / f"analysis-{analysis_id[:12]}.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_manifest = manifest_path.with_name(f".{manifest_path.name}.tmp")
        try:
            tmp_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "analysis_id": analysis_id,
                        "project_id": ctx.project_id,
                        "input_hash": input_hash,
                        "metrics": metrics,
                        "evidence_summary": bundle["summary"],
                        "vision_inference_requests": 0,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_manifest, manifest_path)
        finally:
            tmp_manifest.unlink(missing_ok=True)

        ctx.publish(
            f"analysis-{analysis_id[:12]}",
            manifest_path,
            sha256_file(manifest_path),
            {"kind": "analysis_index", "analysis_id": analysis_id, "input_hash": input_hash},
            len(sources),
            len(sources),
            unit="episodes",
        )

        with tx(True) as db:
            ctx.guard(db)
            db.execute(
                "UPDATE analyses SET state='succeeded', metrics=?, vision_inference_requests=0, updated_at=? WHERE id=?",
                (encode(metrics), time.time(), analysis_id),
            )
            log_audit(
                db,
                ctx.project_id,
                analysis_id,
                "analyze_succeeded",
                {
                    "shots": total_shots,
                    "frames": total_frames,
                    "batches": total_batches,
                    "asr_segments": total_asr,
                    "subtitle_tracks": total_subtitles,
                    "total_seconds": metrics["total_seconds"],
                    "peak_rss_mb": peak_rss_mb,
                    "vision_inference_requests": 0,
                },
            )
            event(
                db,
                ctx.project_id,
                "vision",
                "awaiting_caller",
                analysis_id=analysis_id,
                total_batches=total_batches,
                vision_inference_requests=0,
            )

        return {
            "analysis_id": analysis_id,
            "input_hash": input_hash,
            "shots": total_shots,
            "frames": total_frames,
            "batches": total_batches,
            "asr_segments": total_asr,
            "subtitle_tracks": total_subtitles,
            "vision_inference_requests": 0,
            "metrics": metrics,
        }
    except Exception:
        try:
            with tx(True) as db:
                ctx.guard(db)
                db.execute("UPDATE analyses SET state='failed', updated_at=? WHERE id=?", (time.time(), analysis_id))
        except Exception:
            pass
        raise
