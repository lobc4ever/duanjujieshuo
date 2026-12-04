"""Caller-agent vision batch lifecycle (next/frames/submit/report), validation and analysis DB queries."""
from __future__ import annotations

import json
import time
from pathlib import Path

from api.store import Problem, artifact_rows, digest, encode, enqueue, event, home, project, tx, uid
from .events import build_evidence_and_events
from .media import ProxyTimeMap, sha256_file
from .shots import extract_extra_frames


def log_audit(db, pid: str, analysis_id: str | None, action: str, detail: dict) -> None:
    db.execute(
        "INSERT INTO analysis_audit(project, analysis_id, action, detail, created_at) VALUES(?,?,?,?,?)",
        (pid, analysis_id, action, encode(detail), time.time()),
    )


def current_source_assets(db, pid: str) -> list[dict]:
    sources = [a for a in artifact_rows(db, pid) if a.get("kind") == "source"]
    sources.sort(key=lambda a: (int(a.get("episode", 0)), a["id"]))
    return sources


def compute_analysis_input_hash(sources: list[dict], options: dict) -> str:
    """Deterministic fingerprint binding source asset SHA-256s, episode order and extraction params."""
    canonical = {
        "schema_version": 1,
        "sources": [
            {"id": a["id"], "episode": int(a.get("episode", 0)), "sha256": a["sha256"]}
            for a in sources
        ],
        "options": {
            "proxy_max_edge": int(options.get("proxy_max_edge", 640)),
            "min_shot_ms": int(options.get("min_shot_ms", 500)),
            "max_frames_per_shot": int(options.get("max_frames_per_shot", 6)),
            "max_frames_per_batch": int(options.get("max_frames_per_batch", 12)),
            "ocr_sample_ms": int(options.get("ocr_sample_ms", 250)),
            "asr_model": str(options.get("asr_model", "small")),
            "version_salt": str(options.get("version_salt", "")),
        },
    }
    return "sha256:" + digest(canonical)


def active_analysis_row(db, pid: str):
    return db.execute(
        "SELECT * FROM analyses WHERE project=? AND active=1 ORDER BY created_at DESC LIMIT 1",
        (pid,),
    ).fetchone()


def analysis_summary(db, pid: str) -> dict | None:
    row = active_analysis_row(db, pid)
    if not row:
        return None
    aid = row["id"]
    batches = db.execute(
        "SELECT batch_id, episode, state, claim_count, report_code, report_message, submitted_at FROM vision_batches WHERE analysis_id=? ORDER BY episode, batch_order",
        (aid,),
    ).fetchall()
    total_b = len(batches)
    submitted_b = sum(1 for b in batches if b["state"] == "submitted")
    reported_b = sum(1 for b in batches if b["state"] == "reported")
    pending_b = total_b - submitted_b
    shots_n = db.execute("SELECT COUNT(*) FROM analysis_shots WHERE analysis_id=?", (aid,)).fetchone()[0]
    frames_n = db.execute("SELECT COUNT(*) FROM analysis_frames WHERE analysis_id=?", (aid,)).fetchone()[0]
    asr_n = db.execute("SELECT COUNT(*) FROM analysis_asr WHERE analysis_id=?", (aid,)).fetchone()[0]
    sub_n = db.execute("SELECT COUNT(*) FROM analysis_subtitles WHERE analysis_id=? AND cleared=0", (aid,)).fetchone()[0]
    obs_n = db.execute("SELECT COUNT(*) FROM vision_observations WHERE analysis_id=?", (aid,)).fetchone()[0]
    ev_row = db.execute("SELECT body FROM analysis_events WHERE analysis_id=?", (aid,)).fetchone()
    ev_summary = json.loads(ev_row["body"]).get("summary") if ev_row else None

    if row["state"] == "succeeded" and total_b > 0 and pending_b == 0:
        vision_state = "complete"
    elif reported_b > 0 and pending_b > 0:
        vision_state = "needs_vision_input"
    elif total_b > 0 and pending_b > 0:
        vision_state = "awaiting_caller_vision"
    elif row["state"] in {"queued", "running"}:
        vision_state = "extracting"
    else:
        vision_state = row["state"]

    return {
        "analysis_id": aid,
        "job_id": row["job_id"],
        "input_hash": row["input_hash"],
        "state": row["state"],
        "vision_state": vision_state,
        "vision_inference_requests": int(row["vision_inference_requests"]),
        "options": json.loads(row["options"]),
        "metrics": json.loads(row["metrics"]),
        "counts": {
            "shots": shots_n,
            "frames": frames_n,
            "asr_segments": asr_n,
            "subtitle_tracks": sub_n,
            "vision_batches_total": total_b,
            "vision_batches_submitted": submitted_b,
            "vision_batches_remaining": pending_b,
            "vision_batches_reported": reported_b,
            "vision_observations": obs_n,
        },
        "batches": [dict(b) for b in batches],
        "evidence_summary": ev_summary,
    }


def _load_analysis_records(db, analysis_id: str) -> dict:
    shots = [
        {
            **{k: r[k] for k in ("shot_id", "asset_id", "episode", "shot_index", "source_in_ms", "source_out_ms",
                                  "source_in_pts", "source_out_pts", "proxy_in_ms", "proxy_out_ms",
                                  "motion_avg", "motion_peak")},
            **json.loads(r["meta"] or "{}"),
        }
        for r in db.execute(
            "SELECT * FROM analysis_shots WHERE analysis_id=? ORDER BY episode, shot_index",
            (analysis_id,),
        )
    ]
    frames = [
        {
            "frame_id": r["frame_id"],
            "batch_id": r["batch_id"],
            "shot_id": r["shot_id"],
            "asset_id": r["asset_id"],
            "asset_sha256": r["asset_sha256"],
            "episode": r["episode"],
            "proxy_ms": r["proxy_ms"],
            "source_ms": r["source_ms"],
            "source_pts": r["source_pts"],
            "role": r["role"],
            "relative_path": r["relative_path"],
            "sha256": r["sha256"],
            "width": r["width"],
            "height": r["height"],
            "extra": bool(r["extra"]),
        }
        for r in db.execute(
            "SELECT * FROM analysis_frames WHERE analysis_id=? ORDER BY episode, source_ms, frame_id",
            (analysis_id,),
        )
    ]
    asr = [
        {
            "asr_id": r["asr_id"],
            "asset_id": r["asset_id"],
            "episode": r["episode"],
            "source_in_ms": r["source_in_ms"],
            "source_out_ms": r["source_out_ms"],
            "text": r["text"],
            "confidence": r["confidence"],
            "shot_ids": json.loads(r["shot_ids"]),
            **json.loads(r["meta"] or "{}"),
        }
        for r in db.execute(
            "SELECT * FROM analysis_asr WHERE analysis_id=? ORDER BY episode, source_in_ms",
            (analysis_id,),
        )
    ]
    subtitles = [
        {
            "track_id": r["track_id"],
            "asset_id": r["asset_id"],
            "episode": r["episode"],
            "shot_id": r["shot_id"],
            "start_ms": r["start_ms"],
            "end_ms": r["end_ms"],
            "rect": json.loads(r["rect"]),
            "text": r["text"],
            "confidence": r["confidence"],
            "low_confidence": bool(r["low_confidence"]),
            "line_index": r["line_index"],
            "line_count": r["line_count"],
            "group_id": r["group_id"],
            "samples": r["samples"],
            "edited": bool(r["edited"]),
            "cleared": bool(r["cleared"]),
        }
        for r in db.execute(
            "SELECT * FROM analysis_subtitles WHERE analysis_id=? ORDER BY episode, start_ms, line_index",
            (analysis_id,),
        )
    ]
    observations = [
        {
            "id": r["id"],
            "batch_id": r["batch_id"],
            "shot_id": r["shot_id"],
            "asset_id": r["asset_id"],
            "episode": r["episode"],
            "source_in_ms": r["source_in_ms"],
            "source_out_ms": r["source_out_ms"],
            "status": r["status"],
            "frame_ids": json.loads(r["frame_ids"]),
            "frame_timestamps_ms": json.loads(r["frame_timestamps_ms"]),
            "observation": r["observation"],
            "reason": r["reason"],
            "meta": json.loads(r["meta"] or "{}"),
            "source": r["source"],
            "created_at": r["created_at"],
        }
        for r in db.execute(
            "SELECT * FROM vision_observations WHERE analysis_id=? ORDER BY episode, source_in_ms",
            (analysis_id,),
        )
    ]
    watermarks = [
        {
            "asset_id": r["asset_id"],
            "episode": r["episode"],
            **json.loads(r["body"]),
        }
        for r in db.execute(
            "SELECT * FROM analysis_watermarks WHERE analysis_id=? ORDER BY episode",
            (analysis_id,),
        )
    ]
    return {
        "shots": shots,
        "frames": frames,
        "asr": asr,
        "subtitles": subtitles,
        "observations": observations,
        "watermarks": watermarks,
    }


def rebuild_events_in_tx(db, pid: str, analysis_id: str) -> dict:
    """Rebuild and persist cross-modal evidence, events and ranked highlights inside an active transaction."""
    sources = {a["id"]: a for a in current_source_assets(db, pid)}
    data = _load_analysis_records(db, analysis_id)
    bundle = build_evidence_and_events(
        pid,
        sources,
        data["shots"],
        data["frames"],
        data["asr"],
        data["subtitles"],
        data["observations"],
    )
    now = time.time()
    db.execute(
        "INSERT OR REPLACE INTO analysis_events(analysis_id, project, body, updated_at) VALUES(?,?,?,?)",
        (analysis_id, pid, encode(bundle), now),
    )
    # Also persist human-readable JSON snapshot under project analysis directory.
    out_file = home() / "projects" / pid / "analysis" / "evidence_index.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_name(f".evidence.{uid()[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out_file)
    finally:
        tmp.unlink(missing_ok=True)
    return bundle


def start_analysis(pid: str, options: dict | None = None, *, force: bool = False) -> dict:
    """Enqueue an analysis job for imported sources (reusing matching active analysis unless force=True)."""
    opts = dict(options or {})
    with tx(True) as db:
        p = project(db, pid)
        imp = db.execute("SELECT state, error FROM jobs WHERE id=?", (p["import_id"],)).fetchone()
        if not imp or imp["state"] != "succeeded":
            raise Problem(409, "IMPORT_NOT_READY", import_state=imp["state"] if imp else "missing")
        sources = current_source_assets(db, pid)
        if not sources:
            raise Problem(422, "NO_SOURCE_ASSETS")

        if force and not opts.get("version_salt"):
            opts["version_salt"] = uid()[:12]
        input_hash = compute_analysis_input_hash(sources, opts)

        existing = active_analysis_row(db, pid)
        if existing and not force and existing["input_hash"] == input_hash and existing["state"] in {"queued", "running", "succeeded"}:
            return {
                "project_id": pid,
                "analysis_id": existing["id"],
                "job_id": existing["job_id"],
                "input_hash": existing["input_hash"],
                "state": existing["state"],
                "reused": True,
            }

        # Supersede any previous active analysis and its unsubmitted batches so stale hashes are rejected!
        if existing:
            db.execute("UPDATE analyses SET active=0, updated_at=? WHERE project=? AND active=1", (time.time(), pid))
            db.execute(
                "UPDATE vision_batches SET state='superseded' WHERE analysis_id=? AND state!='submitted'",
                (existing["id"],),
            )

        analysis_id = uid()
        payload = {
            "schema_version": 1,
            "analysis_id": analysis_id,
            "input_hash": input_hash,
            "options": opts,
        }
        job_id = enqueue(db, pid, "analyze", p["revision"], payload)
        now = time.time()
        db.execute(
            """INSERT INTO analyses(id, project, job_id, input_hash, state, options, metrics,
                                    vision_inference_requests, active, created_at, updated_at)
               VALUES(?,?,?,?, 'queued', ?, '{}', 0, 1, ?, ?)""",
            (analysis_id, pid, job_id, input_hash, encode(opts), now, now),
        )
        log_audit(
            db,
            pid,
            analysis_id,
            "analyze_enqueued",
            {"job_id": job_id, "input_hash": input_hash, "force": force, "vision_inference_requests": 0},
        )
        return {
            "project_id": pid,
            "analysis_id": analysis_id,
            "job_id": job_id,
            "input_hash": input_hash,
            "state": "queued",
            "reused": False,
        }


def _nearby_dialogue(asr_rows: list[dict], sub_rows: list[dict], asset_id: str, in_ms: int, out_ms: int, pad_ms: int = 1500) -> list[dict]:
    w_in = max(0, in_ms - pad_ms)
    w_out = out_ms + pad_ms
    items: list[dict] = []
    for a in asr_rows:
        if a["asset_id"] == asset_id and a["source_in_ms"] < w_out and a["source_out_ms"] > w_in:
            items.append(
                {
                    "source": "asr",
                    "source_in_ms": int(a["source_in_ms"]),
                    "source_out_ms": int(a["source_out_ms"]),
                    "text": a["text"],
                }
            )
    for t in sub_rows:
        if t["asset_id"] == asset_id and not t.get("cleared") and t["start_ms"] < w_out and t["end_ms"] > w_in:
            items.append(
                {
                    "source": "ocr",
                    "source_in_ms": int(t["start_ms"]),
                    "source_out_ms": int(t["end_ms"]),
                    "text": t["text"],
                }
            )
    items.sort(key=lambda x: (x["source_in_ms"], x["source"]))
    return items


def vision_next(pid: str, *, auto_analyze: bool = True) -> dict:
    """Claim the next unsubmitted vision batch (supporting breakpoint re-claim and pending/complete states)."""
    project_root = home() / "projects" / pid
    with tx(True) as db:
        p = project(db, pid)
        imp = db.execute("SELECT state, error FROM jobs WHERE id=?", (p["import_id"],)).fetchone()
        if not imp or imp["state"] in {"queued", "running"}:
            return {
                "state": "pending",
                "project_id": pid,
                "stage": "import",
                "reason": "IMPORT_IN_PROGRESS",
                "retry_after_ms": 1000,
                "vision_inference_requests": 0,
            }
        if imp["state"] in {"needs_input", "failed"}:
            raise Problem(409, "IMPORT_NOT_READY", import_state=imp["state"], error=json.loads(imp["error"] or "null"))

        analysis = active_analysis_row(db, pid)
        if not analysis:
            if not auto_analyze:
                return {
                    "state": "pending",
                    "project_id": pid,
                    "stage": "analyze",
                    "reason": "ANALYSIS_NOT_STARTED",
                    "retry_after_ms": 1000,
                    "vision_inference_requests": 0,
                }
            # Auto-enqueue analysis on first `vision next` after import finishes.
            sources = current_source_assets(db, pid)
            if not sources:
                raise Problem(422, "NO_SOURCE_ASSETS")
            opts: dict = {}
            input_hash = compute_analysis_input_hash(sources, opts)
            aid = uid()
            payload = {"schema_version": 1, "analysis_id": aid, "input_hash": input_hash, "options": opts}
            jid = enqueue(db, pid, "analyze", p["revision"], payload)
            now = time.time()
            db.execute(
                """INSERT INTO analyses(id, project, job_id, input_hash, state, options, metrics,
                                        vision_inference_requests, active, created_at, updated_at)
                   VALUES(?,?,?,?, 'queued', ?, '{}', 0, 1, ?, ?)""",
                (aid, pid, jid, input_hash, encode(opts), now, now),
            )
            log_audit(db, pid, aid, "analyze_auto_enqueued", {"job_id": jid, "input_hash": input_hash, "vision_inference_requests": 0})
            return {
                "state": "pending",
                "project_id": pid,
                "analysis_id": aid,
                "job_id": jid,
                "stage": "analyze",
                "reason": "EXTRACTING_FRAMES",
                "retry_after_ms": 1000,
                "vision_inference_requests": 0,
            }

        aid = analysis["id"]
        if analysis["state"] == "failed":
            job = db.execute("SELECT error FROM jobs WHERE id=?", (analysis["job_id"],)).fetchone()
            raise Problem(422, "ANALYSIS_FAILED", analysis_id=aid, error=json.loads(job["error"] or "null") if job else None)

        batches = db.execute(
            "SELECT * FROM vision_batches WHERE analysis_id=? ORDER BY episode, batch_order",
            (aid,),
        ).fetchall()
        total_batches = len(batches)
        submitted_batches = sum(1 for b in batches if b["state"] == "submitted")
        candidate = next((b for b in batches if b["state"] in {"pending", "leased", "reported"}), None)

        if candidate is None:
            if analysis["state"] in {"queued", "running"}:
                return {
                    "state": "pending",
                    "project_id": pid,
                    "analysis_id": aid,
                    "job_id": analysis["job_id"],
                    "stage": "analyze",
                    "reason": "EXTRACTING_FRAMES",
                    "retry_after_ms": 1000,
                    "progress": {
                        "submitted_batches": submitted_batches,
                        "total_batches": total_batches,
                        "remaining_batches": max(0, total_batches - submitted_batches),
                    },
                    "vision_inference_requests": int(analysis["vision_inference_requests"]),
                }
            # Analysis succeeded and all batches are submitted -> complete!
            ev_row = db.execute("SELECT body FROM analysis_events WHERE analysis_id=?", (aid,)).fetchone()
            ev_summary = json.loads(ev_row["body"]).get("summary") if ev_row else {}
            return {
                "state": "complete",
                "project_id": pid,
                "analysis_id": aid,
                "input_hash": analysis["input_hash"],
                "submitted_batches": submitted_batches,
                "total_batches": total_batches,
                "evidence_summary": ev_summary,
                "vision_inference_requests": int(analysis["vision_inference_requests"]),
            }

        # Claim or re-claim (breakpoint resume) the candidate batch.
        bid = candidate["batch_id"]
        now = time.time()
        new_claims = int(candidate["claim_count"]) + 1
        reclaimed = new_claims > 1
        previous_report = (
            {
                "code": candidate["report_code"],
                "message": candidate["report_message"],
                "reported_at": candidate["reported_at"],
            }
            if candidate["report_code"]
            else None
        )
        db.execute(
            "UPDATE vision_batches SET state='leased', claim_count=?, last_claimed_at=? WHERE analysis_id=? AND batch_id=?",
            (new_claims, now, aid, bid),
        )
        event(
            db,
            pid,
            "vision",
            "batch_claimed",
            batch_id=bid,
            analysis_id=aid,
            reclaimed=reclaimed,
            claim_count=new_claims,
            completed=submitted_batches,
            total=total_batches,
            unit="batches",
        )
        log_audit(
            db,
            pid,
            aid,
            "vision_next",
            {"batch_id": bid, "claim_count": new_claims, "reclaimed": reclaimed, "vision_inference_requests": 0},
        )

        shot_ids = json.loads(candidate["shot_ids"])
        data = _load_analysis_records(db, aid)
        shots_by_id = {s["shot_id"]: s for s in data["shots"]}
        frames_for_batch = [f for f in data["frames"] if f["batch_id"] == bid]
        frames_for_batch.sort(key=lambda f: (shot_ids.index(f["shot_id"]) if f["shot_id"] in shot_ids else 9999, f["source_ms"], f["frame_id"]))

        shot_entries = []
        for sid in shot_ids:
            sh = shots_by_id[sid]
            s_frames = [f["frame_id"] for f in frames_for_batch if f["shot_id"] == sid]
            shot_entries.append(
                {
                    "shot_id": sid,
                    "asset_id": sh["asset_id"],
                    "episode": int(sh["episode"]),
                    "source_in_ms": int(sh["source_in_ms"]),
                    "source_out_ms": int(sh["source_out_ms"]),
                    "source_in_pts": int(sh["source_in_pts"]),
                    "source_out_pts": int(sh["source_out_pts"]),
                    "duration_ms": int(sh["source_out_ms"] - sh["source_in_ms"]),
                    "frame_ids": s_frames,
                    "nearby_dialogue": _nearby_dialogue(data["asr"], data["subtitles"], sh["asset_id"], sh["source_in_ms"], sh["source_out_ms"]),
                }
            )

        frame_entries = []
        for f in frames_for_batch:
            local_path = (project_root / f["relative_path"]).resolve()
            sh = shots_by_id[f["shot_id"]]
            frame_entries.append(
                {
                    "frame_id": f["frame_id"],
                    "path": str(local_path),
                    "relative_path": f["relative_path"],
                    "url": f"/projects/{pid}/analysis/frames/{f['frame_id']}",
                    "asset_id": f["asset_id"],
                    "asset_sha256": f["asset_sha256"],
                    "episode": int(f["episode"]),
                    "shot_id": f["shot_id"],
                    "source_ms": int(f["source_ms"]),
                    "source_pts": int(f["source_pts"]),
                    "proxy_ms": int(f["proxy_ms"]),
                    "role": f["role"],
                    "width": int(f["width"]),
                    "height": int(f["height"]),
                    "sha256": f["sha256"],
                    "extra": bool(f["extra"]),
                    "nearby_dialogue": _nearby_dialogue(data["asr"], data["subtitles"], sh["asset_id"], f["source_ms"], f["source_ms"] + 1),
                }
            )

        return {
            "state": "ready",
            "project_id": pid,
            "analysis_id": aid,
            "batch_id": bid,
            "input_hash": candidate["input_hash"],
            "asset_id": candidate["asset_id"],
            "asset_sha256": candidate["asset_sha256"],
            "episode": int(candidate["episode"]),
            "reclaimed": reclaimed,
            "claim_count": new_claims,
            "previous_report": previous_report,
            "progress": {
                "submitted_batches": submitted_batches,
                "total_batches": total_batches,
                "remaining_batches": total_batches - submitted_batches,
            },
            "shots": shot_entries,
            "frames": frame_entries,
            "vision_inference_requests": int(analysis["vision_inference_requests"]),
        }


def vision_extra_frames(
    pid: str,
    shot_id: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    count: int = 4,
    interval_ms: int | None = None,
) -> dict:
    """Extract additional frames within a shot's source time range and attach them to its batch."""
    project_root = home() / "projects" / pid
    with tx() as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        sh_row = db.execute("SELECT * FROM analysis_shots WHERE analysis_id=? AND shot_id=?", (aid, shot_id)).fetchone()
        if not sh_row:
            raise Problem(404, "SHOT_NOT_FOUND", shot_id=shot_id)
        batch_row = None
        for b in db.execute("SELECT * FROM vision_batches WHERE analysis_id=?", (aid,)):
            if shot_id in json.loads(b["shot_ids"]):
                batch_row = b
                break
        if not batch_row:
            raise Problem(404, "VISION_BATCH_NOT_FOUND", shot_id=shot_id)
        if batch_row["state"] == "submitted":
            raise Problem(409, "BATCH_ALREADY_SUBMITTED", batch_id=batch_row["batch_id"])
        existing_extra = db.execute(
            "SELECT COUNT(*) FROM analysis_frames WHERE analysis_id=? AND asset_id=? AND extra=1",
            (aid, sh_row["asset_id"]),
        ).fetchone()[0]
        shot = dict(sh_row)
        batch_id = batch_row["batch_id"]
        input_hash = batch_row["input_hash"]

    ep_dir = project_root / "analysis" / "proxies" / shot["asset_id"]
    proxy_path = ep_dir / "proxy.mp4"
    map_path = ep_dir / "time_map.json"
    if not proxy_path.is_file() or not map_path.is_file():
        raise Problem(410, "ANALYSIS_PROXY_MISSING", asset_id=shot["asset_id"])
    tmap = ProxyTimeMap.from_dict(json.loads(map_path.read_text(encoding="utf-8")))
    frames_dir = project_root / "analysis" / "frames" / shot["asset_id"]

    extracted = extract_extra_frames(
        proxy_path,
        shot,
        tmap,
        frames_dir,
        start_ms=start_ms,
        end_ms=end_ms,
        count=count,
        interval_ms=interval_ms,
        existing_seq_start=int(existing_extra) + 1,
    )

    out_frames = []
    with tx(True) as db:
        # Re-verify analysis is still active and batch not submitted.
        cur = active_analysis_row(db, pid)
        if not cur or cur["id"] != aid:
            raise Problem(409, "STALE_ANALYSIS", analysis_id=aid)
        brow = db.execute("SELECT state FROM vision_batches WHERE analysis_id=? AND batch_id=?", (aid, batch_id)).fetchone()
        if not brow or brow["state"] == "submitted":
            raise Problem(409, "BATCH_ALREADY_SUBMITTED", batch_id=batch_id)

        for f in extracted:
            rel = f["file_path"].resolve().relative_to(project_root.resolve()).as_posix()
            db.execute(
                """INSERT INTO analysis_frames(analysis_id, frame_id, project, batch_id, shot_id, asset_id,
                                               asset_sha256, episode, proxy_ms, source_ms, source_pts, role,
                                               relative_path, sha256, width, height, extra)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (
                    aid,
                    f["frame_id"],
                    pid,
                    batch_id,
                    shot_id,
                    f["asset_id"],
                    f["asset_sha256"],
                    f["episode"],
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
            out_frames.append(
                {
                    "frame_id": f["frame_id"],
                    "path": str(f["file_path"].resolve()),
                    "relative_path": rel,
                    "url": f"/projects/{pid}/analysis/frames/{f['frame_id']}",
                    "asset_id": f["asset_id"],
                    "asset_sha256": f["asset_sha256"],
                    "episode": int(f["episode"]),
                    "shot_id": shot_id,
                    "source_ms": int(f["source_ms"]),
                    "source_pts": int(f["source_pts"]),
                    "proxy_ms": int(f["proxy_ms"]),
                    "role": "extra",
                    "width": int(f["width"]),
                    "height": int(f["height"]),
                    "sha256": f["sha256"],
                    "extra": True,
                }
            )
        log_audit(
            db,
            pid,
            aid,
            "vision_frames",
            {"shot_id": shot_id, "batch_id": batch_id, "count": len(out_frames), "vision_inference_requests": 0},
        )
    return {
        "project_id": pid,
        "analysis_id": aid,
        "batch_id": batch_id,
        "shot_id": shot_id,
        "input_hash": input_hash,
        "frames": out_frames,
        "vision_inference_requests": 0,
    }


def _canonical_submission(batch_id: str, input_hash: str, shots: list[dict]) -> tuple[str, list[dict]]:
    normalized = []
    for s in sorted(shots, key=lambda x: x["shot_id"]):
        entry = {
            "shot_id": s["shot_id"],
            "status": s["status"],
            "frame_ids": list(s["frame_ids"]),
            "observation": (s.get("observation") or "").strip(),
            "reason": (s.get("reason") or "").strip() or None,
            "meta": {
                k: s[k]
                for k in ("characters", "actions", "scene_change", "emotion", "conflict", "cause", "effect", "unresolved_question")
                if k in s and s[k] is not None
            },
        }
        normalized.append(entry)
    sub_hash = "sha256:" + digest({"batch_id": batch_id, "input_hash": input_hash, "shots": normalized})
    return sub_hash, normalized


def vision_submit(pid: str, payload: dict) -> dict:
    """Validate fingerprint, batch coverage, frame ownership and atomically store caller vision observations."""
    body_pid = payload.get("project_id")
    if body_pid is not None and body_pid != pid:
        raise Problem(422, "PROJECT_ID_MISMATCH", expected=pid, received=body_pid)

    batch_id = payload["batch_id"]
    input_hash = payload["input_hash"]
    shots_in = payload["shots"]

    with tx(True) as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]

        batch = db.execute(
            "SELECT * FROM vision_batches WHERE analysis_id=? AND batch_id=?",
            (aid, batch_id),
        ).fetchone()
        if not batch:
            # Check if batch belonged to an older superseded analysis so the error clearly identifies staleness.
            old = db.execute(
                "SELECT analysis_id, input_hash FROM vision_batches WHERE project=? AND batch_id=? ORDER BY rowid DESC LIMIT 1",
                (pid, batch_id),
            ).fetchone()
            if old:
                raise Problem(
                    409,
                    "STALE_INPUT_HASH",
                    batch_id=batch_id,
                    expected_input_hash=analysis["input_hash"],
                    received_input_hash=input_hash,
                    message="Batch belongs to a superseded analysis version.",
                )
            raise Problem(404, "VISION_BATCH_NOT_FOUND", batch_id=batch_id)

        # 1. Material / analysis fingerprint validation (旧指纹拒收).
        if batch["state"] == "superseded" or input_hash != batch["input_hash"] or input_hash != analysis["input_hash"]:
            raise Problem(
                409,
                "STALE_INPUT_HASH",
                batch_id=batch_id,
                expected_input_hash=batch["input_hash"],
                received_input_hash=input_hash,
                message="Input fingerprint does not match the current active analysis batch.",
            )

        # Also verify the registered source asset SHA-256 still matches the batch's asset_sha256.
        src_row = db.execute(
            "SELECT sha256, path, ready FROM artifacts WHERE project=? AND id=?",
            (pid, batch["asset_id"]),
        ).fetchone()
        if not src_row or not src_row["ready"] or src_row["sha256"] != batch["asset_sha256"]:
            raise Problem(
                409,
                "STALE_ASSET_FINGERPRINT",
                batch_id=batch_id,
                asset_id=batch["asset_id"],
                expected_asset_sha256=batch["asset_sha256"],
                current_asset_sha256=src_row["sha256"] if src_row else None,
            )
        src_file = home() / "projects" / pid / src_row["path"]
        if not src_file.is_file() or sha256_file(src_file) != batch["asset_sha256"]:
            raise Problem(
                409,
                "STALE_ASSET_FINGERPRINT",
                batch_id=batch_id,
                asset_id=batch["asset_id"],
                message="Source asset file on disk no longer matches batch fingerprint.",
            )

        # 2. Batch shot coverage validation (校验批次覆盖).
        expected_shots = json.loads(batch["shot_ids"])
        expected_set = set(expected_shots)
        seen_shots: set[str] = set()
        dup_shots: list[str] = []
        unexpected_shots: list[str] = []
        for s in shots_in:
            sid = s["shot_id"]
            if sid in seen_shots:
                dup_shots.append(sid)
            seen_shots.add(sid)
            if sid not in expected_set:
                unexpected_shots.append(sid)
        if dup_shots:
            raise Problem(422, "DUPLICATE_SHOT_OBSERVATION", batch_id=batch_id, duplicate_shot_ids=sorted(set(dup_shots)))
        if unexpected_shots:
            raise Problem(422, "FOREIGN_SHOT_IN_BATCH", batch_id=batch_id, unexpected_shot_ids=sorted(set(unexpected_shots)))
        missing_shots = [sid for sid in expected_shots if sid not in seen_shots]
        if missing_shots:
            raise Problem(422, "INCOMPLETE_BATCH_COVERAGE", batch_id=batch_id, missing_shot_ids=missing_shots)

        # 3. Frame ownership validation (校验帧归属 / 外批帧拒收).
        all_frames = {
            r["frame_id"]: dict(r)
            for r in db.execute(
                "SELECT frame_id, batch_id, shot_id, source_ms, source_pts FROM analysis_frames WHERE analysis_id=?",
                (aid,),
            )
        }
        shots_by_id = {
            r["shot_id"]: dict(r)
            for r in db.execute("SELECT * FROM analysis_shots WHERE analysis_id=?", (aid,))
        }

        unknown_frames: list[str] = []
        foreign_frames: dict[str, dict] = {}
        mismatched_frames: dict[str, dict] = {}

        for s in shots_in:
            sid = s["shot_id"]
            status = s["status"]
            fids = s["frame_ids"]
            if status == "observed":
                if not fids:
                    raise Problem(422, "FRAME_IDS_REQUIRED", shot_id=sid, batch_id=batch_id)
                if not (s.get("observation") or "").strip():
                    raise Problem(422, "OBSERVATION_REQUIRED", shot_id=sid, batch_id=batch_id)
            else:
                if not ((s.get("reason") or "").strip() or (s.get("observation") or "").strip()):
                    raise Problem(422, "UNCERTAIN_REASON_REQUIRED", shot_id=sid, batch_id=batch_id)

            for fid in fids:
                finfo = all_frames.get(fid)
                if not finfo:
                    unknown_frames.append(fid)
                elif finfo["batch_id"] != batch_id:
                    foreign_frames[fid] = {"owner_batch_id": finfo["batch_id"], "owner_shot_id": finfo["shot_id"]}
                elif finfo["shot_id"] != sid:
                    mismatched_frames[fid] = {"expected_shot_id": sid, "owner_shot_id": finfo["shot_id"]}

        if foreign_frames:
            raise Problem(
                422,
                "FOREIGN_FRAME_ID",
                batch_id=batch_id,
                foreign_frame_ids=sorted(foreign_frames.keys()),
                owners=foreign_frames,
                message="Submission cites frame_id(s) belonging to a different batch.",
            )
        if unknown_frames:
            raise Problem(
                422,
                "UNKNOWN_FRAME_ID",
                batch_id=batch_id,
                unknown_frame_ids=sorted(set(unknown_frames)),
                message="Submission cites frame_id(s) not registered in the active analysis.",
            )
        if mismatched_frames:
            raise Problem(
                422,
                "FRAME_SHOT_MISMATCH",
                batch_id=batch_id,
                mismatched_frame_ids=sorted(mismatched_frames.keys()),
                details=mismatched_frames,
                message="Submission cites frame_id(s) belonging to another shot within the batch.",
            )

        # 4. Idempotency vs Conflict detection (相同提交幂等和冲突提示).
        sub_hash, normalized = _canonical_submission(batch_id, input_hash, shots_in)
        if batch["state"] == "submitted":
            if batch["submission_hash"] == sub_hash:
                receipt = json.loads(batch["receipt"])
                receipt["idempotent"] = True
                log_audit(db, pid, aid, "vision_submit_idempotent", {"batch_id": batch_id, "submission_hash": sub_hash})
                return receipt
            raise Problem(
                409,
                "VISION_SUBMISSION_CONFLICT",
                batch_id=batch_id,
                existing_submission_hash=batch["submission_hash"],
                received_submission_hash=sub_hash,
                message="Batch was already submitted with different observations.",
            )

        # 5. Atomic persistence + source timecode resolution from frame manifest.
        now = time.time()
        obs_records = []
        for s in normalized:
            sid = s["shot_id"]
            sh = shots_by_id[sid]
            f_timestamps = [int(all_frames[fid]["source_ms"]) for fid in s["frame_ids"]]
            obs_id = uid()
            obs_text = s["observation"] if s["status"] == "observed" else (s["observation"] or s["reason"] or "")
            db.execute(
                """INSERT INTO vision_observations(
                       id, analysis_id, project, batch_id, shot_id, asset_id, episode,
                       source_in_ms, source_out_ms, status, frame_ids, frame_timestamps_ms,
                       observation, reason, meta, source, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'caller_agent', ?)""",
                (
                    obs_id,
                    aid,
                    pid,
                    batch_id,
                    sid,
                    sh["asset_id"],
                    int(sh["episode"]),
                    int(sh["source_in_ms"]),
                    int(sh["source_out_ms"]),
                    s["status"],
                    encode(s["frame_ids"]),
                    encode(f_timestamps),
                    obs_text,
                    s["reason"],
                    encode(s["meta"]),
                    now,
                ),
            )
            obs_records.append(
                {
                    "observation_id": obs_id,
                    "shot_id": sid,
                    "asset_id": sh["asset_id"],
                    "episode": int(sh["episode"]),
                    "status": s["status"],
                    "source_in_ms": int(sh["source_in_ms"]),
                    "source_out_ms": int(sh["source_out_ms"]),
                    "frame_ids": s["frame_ids"],
                    "frame_timestamps_ms": f_timestamps,
                    "source": "caller_agent",
                }
            )

        total_batches = db.execute("SELECT COUNT(*) FROM vision_batches WHERE analysis_id=?", (aid,)).fetchone()[0]
        submitted_before = db.execute(
            "SELECT COUNT(*) FROM vision_batches WHERE analysis_id=? AND state='submitted'",
            (aid,),
        ).fetchone()[0]
        submitted_now = submitted_before + 1
        all_done = analysis["state"] == "succeeded" and submitted_now >= total_batches

        receipt = {
            "project_id": pid,
            "analysis_id": aid,
            "batch_id": batch_id,
            "input_hash": input_hash,
            "submission_hash": sub_hash,
            "state": "submitted",
            "idempotent": False,
            "source": "caller_agent",
            "observations": obs_records,
            "progress": {
                "submitted_batches": submitted_now,
                "total_batches": total_batches,
                "remaining_batches": max(0, total_batches - submitted_now),
            },
            "all_batches_complete": all_done,
            "vision_inference_requests": int(analysis["vision_inference_requests"]),
        }

        db.execute(
            """UPDATE vision_batches
               SET state='submitted', submission_hash=?, submitted_at=?, receipt=?,
                   report_code=NULL, report_message=NULL, reported_at=NULL
               WHERE analysis_id=? AND batch_id=?""",
            (sub_hash, now, encode(receipt), aid, batch_id),
        )
        event(
            db,
            pid,
            "vision",
            "batch_submitted",
            analysis_id=aid,
            batch_id=batch_id,
            completed=submitted_now,
            total=total_batches,
            unit="batches",
        )

        # Immediately refresh cross-modal events and highlights with the new vision evidence!
        bundle = rebuild_events_in_tx(db, pid, aid)
        receipt["evidence_summary"] = bundle["summary"]
        db.execute(
            "UPDATE vision_batches SET receipt=? WHERE analysis_id=? AND batch_id=?",
            (encode(receipt), aid, batch_id),
        )
        if all_done:
            event(db, pid, "vision", "complete", analysis_id=aid, completed=submitted_now, total=total_batches, unit="batches")
            event(db, pid, "analysis", "evidence_ready", analysis_id=aid, events=bundle["summary"]["events"], highlights=bundle["summary"]["highlights"])
        log_audit(
            db,
            pid,
            aid,
            "vision_submit",
            {"batch_id": batch_id, "shots": len(obs_records), "submission_hash": sub_hash, "vision_inference_requests": 0},
        )
        return receipt


def vision_report(pid: str, batch_id: str, code: str, *, message: str = "", input_hash: str | None = None) -> dict:
    """Record a caller vision limitation (e.g. VISION_INPUT_UNAVAILABLE) while retaining the pending batch."""
    with tx(True) as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        batch = db.execute(
            "SELECT * FROM vision_batches WHERE analysis_id=? AND batch_id=?",
            (aid, batch_id),
        ).fetchone()
        if not batch:
            raise Problem(404, "VISION_BATCH_NOT_FOUND", batch_id=batch_id)
        if input_hash is not None and input_hash != batch["input_hash"]:
            raise Problem(
                409,
                "STALE_INPUT_HASH",
                batch_id=batch_id,
                expected_input_hash=batch["input_hash"],
                received_input_hash=input_hash,
            )
        if batch["state"] == "submitted":
            raise Problem(409, "BATCH_ALREADY_SUBMITTED", batch_id=batch_id)

        now = time.time()
        rid = uid()
        db.execute(
            "INSERT INTO vision_reports(id, analysis_id, project, batch_id, code, message, created_at) VALUES(?,?,?,?,?,?,?)",
            (rid, aid, pid, batch_id, code, message, now),
        )
        db.execute(
            """UPDATE vision_batches
               SET state='reported', report_code=?, report_message=?, reported_at=?
               WHERE analysis_id=? AND batch_id=?""",
            (code, message, now, aid, batch_id),
        )
        event(db, pid, "vision", "needs_input", analysis_id=aid, batch_id=batch_id, error_code=code)
        log_audit(
            db,
            pid,
            aid,
            "vision_report",
            {"batch_id": batch_id, "code": code, "message": message, "vision_inference_requests": 0},
        )
        return {
            "report_id": rid,
            "project_id": pid,
            "analysis_id": aid,
            "batch_id": batch_id,
            "input_hash": batch["input_hash"],
            "state": "reported",
            "retained": True,
            "code": code,
            "message": message,
            "vision_inference_requests": int(analysis["vision_inference_requests"]),
        }


def update_subtitle_track(pid: str, track_id: str, *, rect: list[float] | None = None, text: str | None = None, cleared: bool | None = None) -> dict:
    """Allow manual workbench correction or clearing of a detected subtitle box track."""
    with tx(True) as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        row = db.execute(
            "SELECT * FROM analysis_subtitles WHERE analysis_id=? AND track_id=?",
            (aid, track_id),
        ).fetchone()
        if not row:
            raise Problem(404, "SUBTITLE_TRACK_NOT_FOUND", track_id=track_id)

        new_rect = json.loads(row["rect"]) if rect is None else [float(v) for v in rect]
        if len(new_rect) != 4 or any(v < 0 or v > 1 for v in new_rect) or new_rect[2] <= 0 or new_rect[3] <= 0:
            raise Problem(422, "INVALID_SUBTITLE_RECT", rect=new_rect)
        new_text = row["text"] if text is None else str(text)
        new_cleared = int(row["cleared"]) if cleared is None else int(bool(cleared))
        db.execute(
            """UPDATE analysis_subtitles
               SET rect=?, text=?, cleared=?, edited=1, low_confidence=0
               WHERE analysis_id=? AND track_id=?""",
            (encode(new_rect), new_text, new_cleared, aid, track_id),
        )
        rebuild_events_in_tx(db, pid, aid)
        event(db, pid, "analysis", "subtitle_updated", analysis_id=aid, track_id=track_id, cleared=bool(new_cleared))
        updated = db.execute(
            "SELECT * FROM analysis_subtitles WHERE analysis_id=? AND track_id=?",
            (aid, track_id),
        ).fetchone()
        return {
            "track_id": updated["track_id"],
            "asset_id": updated["asset_id"],
            "episode": updated["episode"],
            "shot_id": updated["shot_id"],
            "start_ms": updated["start_ms"],
            "end_ms": updated["end_ms"],
            "rect": json.loads(updated["rect"]),
            "text": updated["text"],
            "confidence": updated["confidence"],
            "low_confidence": bool(updated["low_confidence"]),
            "line_index": updated["line_index"],
            "line_count": updated["line_count"],
            "group_id": updated["group_id"],
            "edited": bool(updated["edited"]),
            "cleared": bool(updated["cleared"]),
        }


def get_analysis_detail(pid: str) -> dict:
    with tx() as db:
        project(db, pid)
        summary = analysis_summary(db, pid)
        if not summary:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = summary["analysis_id"]
        audit = [
            {"seq": r["seq"], "action": r["action"], "detail": json.loads(r["detail"]), "created_at": r["created_at"]}
            for r in db.execute("SELECT * FROM analysis_audit WHERE analysis_id=? ORDER BY seq", (aid,))
        ]
        reports = [
            dict(r)
            for r in db.execute("SELECT * FROM vision_reports WHERE analysis_id=? ORDER BY created_at", (aid,))
        ]
        return {**summary, "reports": reports, "audit_log": audit}


def get_analysis_shots(pid: str) -> dict:
    with tx() as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        data = _load_analysis_records(db, aid)
        obs_by_shot = {o["shot_id"]: o for o in data["observations"]}
        frames_by_shot: dict[str, list[dict]] = {}
        for f in data["frames"]:
            frames_by_shot.setdefault(f["shot_id"], []).append(
                {**f, "url": f"/projects/{pid}/analysis/frames/{f['frame_id']}"}
            )
        shots_out = []
        for s in data["shots"]:
            shots_out.append(
                {
                    **s,
                    "frames": frames_by_shot.get(s["shot_id"], []),
                    "observation": obs_by_shot.get(s["shot_id"]),
                    "playback": {
                        "asset_id": s["asset_id"],
                        "artifact_url": f"/projects/{pid}/artifacts/{s['asset_id']}",
                        "source_in_ms": s["source_in_ms"],
                        "source_out_ms": s["source_out_ms"],
                    },
                }
            )
        return {
            "project_id": pid,
            "analysis_id": aid,
            "input_hash": analysis["input_hash"],
            "shots": shots_out,
        }


def get_analysis_subtitles(pid: str) -> dict:
    with tx() as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        data = _load_analysis_records(db, aid)
        return {
            "project_id": pid,
            "analysis_id": aid,
            "input_hash": analysis["input_hash"],
            "tracks": data["subtitles"],
            "watermarks": data["watermarks"],
        }


def get_analysis_evidence(pid: str) -> dict:
    with tx() as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "ANALYSIS_NOT_FOUND")
        aid = analysis["id"]
        row = db.execute("SELECT body FROM analysis_events WHERE analysis_id=?", (aid,)).fetchone()
        if not row:
            raise Problem(404, "EVIDENCE_NOT_READY")
        bundle = json.loads(row["body"])
        data = _load_analysis_records(db, aid)
        return {
            **bundle,
            "analysis_id": aid,
            "input_hash": analysis["input_hash"],
            "state": analysis["state"],
            "metrics": json.loads(analysis["metrics"]),
            "vision_inference_requests": int(analysis["vision_inference_requests"]),
            "asr_segments": data["asr"],
            "subtitle_tracks": data["subtitles"],
            "watermarks": data["watermarks"],
            "vision_observations": data["observations"],
        }


def resolve_frame_file(pid: str, frame_id: str) -> Path:
    with tx() as db:
        project(db, pid)
        analysis = active_analysis_row(db, pid)
        if not analysis:
            raise Problem(404, "FRAME_NOT_FOUND", frame_id=frame_id)
        row = db.execute(
            "SELECT relative_path FROM analysis_frames WHERE analysis_id=? AND frame_id=?",
            (analysis["id"], frame_id),
        ).fetchone()
        if not row:
            raise Problem(404, "FRAME_NOT_FOUND", frame_id=frame_id)
        path = home() / "projects" / pid / row["relative_path"]
        if not path.is_file():
            raise Problem(410, "FRAME_FILE_MISSING", frame_id=frame_id)
        return path
