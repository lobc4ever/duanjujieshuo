"""Immutable input jobs; a stale worker can never overwrite a newer draft."""
from copy import deepcopy
import json

from api.store import (Problem, artifact_rows, current_draft, digest, encode, enqueue, event,
                       project, revision, save_draft, tx)
from analysis.vision import analysis_summary, get_analysis_evidence
from timeline.diagnostics import diagnose, outro_duration
from timeline.speech import WindowsSpeech, segment_voice
from timeline.writing import (WrittenPlan, automatic_plan, evidence_snapshot, ledger_hash,
                              ordered_events, prerequisite_closure, resolve_plan)


def media_assets(db, pid, draft):
    media = [a for a in artifact_rows(db, pid) if a["kind"] in {"source", "outro", "voice"}]
    result = [{k: a[k] for k in ("id", "kind", "path", "sha256", "duration_ms", "episode") if k in a} for a in media]
    result.extend(a for a in draft["assets"] if a.get("kind") == "bgm")
    return result


def enqueue_unique(db, pid, kind, base, payload):
    fingerprint = digest(payload)
    found = db.execute("SELECT id FROM jobs WHERE project=? AND kind=? AND revision=? AND input_hash=? AND state IN ('queued','running','succeeded') ORDER BY rowid DESC LIMIT 1",
                       (pid, kind, base, fingerprint)).fetchone()
    return found[0] if found else enqueue(db, pid, kind, base, payload)


def start_compose(pid, base_rev, plan=None, style=None, tts=None):
    # Expensive read occurs outside the write transaction, then its hash is rechecked in the worker.
    ledger = get_analysis_evidence(pid)
    with tx(True) as db:
        draft = deepcopy(current_draft(db, pid, base_rev))
        summary = analysis_summary(db, pid)
        if summary["vision_state"] != "complete":
            raise Problem(422, "VISION_REQUIRED", progress=summary["counts"], next_action="duanju vision next PROJECT")
        draft["assets"] = media_assets(db, pid, draft)
        if any(a["kind"] == "outro" for a in draft["assets"]) and not draft.get("outro"):
            draft["outro"] = {"asset_id": "outro", "audio": "keep"}
        if draft["segments"] and not plan:
            # An existing storyboard is an editorial decision, including deletions/reordering.
            if not draft.get("generation"):
                raise Problem(409, "EXISTING_MANUAL_DRAFT", next_action="使用 voice 配音，或提交明确的分镜计划。")
            if draft["generation"]["evidence_hash"] != ledger_hash(ledger):
                raise Problem(409, "STALE_EVIDENCE", next_action="重新取得 writing 包并提交对应的分镜计划。")
        else:
            selected = WrittenPlan.model_validate(plan) if plan else automatic_plan(ledger, style or draft["config"].get("style") or "平实", outro_duration(draft))
            segments = resolve_plan(selected, ledger)
            manual = {s["segment_id"]: s for s in draft["segments"] if s.get("text_origin") == "manual"}
            if set(manual) - {s["segment_id"] for s in segments}:
                raise Problem(409, "MANUAL_SEGMENTS_WOULD_BE_REMOVED", segment_ids=sorted(manual))
            for s in segments:
                if s["segment_id"] in manual:
                    prior = manual[s["segment_id"]]
                    if prior.get("event_ids") != s["event_ids"]:
                        raise Problem(409, "MANUAL_EVIDENCE_CHANGED", segment_id=s["segment_id"])
                    s["text"], s["text_origin"] = prior["text"], "manual"
            draft["segments"] = segments
            draft["config"]["style"] = selected.style
            draft["generation"] = dict(version=1, writer="caller" if plan else "evidence-extractive-v2",
                                        evidence_hash=ledger_hash(ledger), evidence=evidence_snapshot(ledger),
                                        cliffhanger_event_id=selected.cliffhanger_event_id,
                                        editorial_review_required=bool(plan))
        draft["generation"]["tts"] = tts or draft["generation"].get("tts", {})
        payload = dict(draft=draft, base_rev=base_rev, evidence_hash=ledger_hash(ledger))
        return {"job_id": enqueue_unique(db, pid, "compose", base_rev, payload), "base_revision": base_rev}


def queue_voice(db, pid, draft, tts=None):
    payload = dict(draft=deepcopy(draft), base_rev=draft["revision"])
    if tts is not None:
        payload["tts"] = tts
    return enqueue_unique(db, pid, "voice", draft["revision"], payload)


def maybe_auto_compose(pid):
    with tx() as db:
        p = project(db, pid)
        config = json.loads(p["config"])
        if not config.get("auto_draft") or p["revision"] != 0:
            return None
        summary = analysis_summary(db, pid)
        if not summary or summary["vision_state"] != "complete":
            return None
        base = p["revision"]
    try:
        return start_compose(pid, base, tts=config.get("tts"))
    except Problem as exc:
        with tx(True) as db:
            event(db, pid, "compose", "needs_input", error=exc.detail, error_code=exc.detail["code"])
        return {"state": "needs_input", "error": exc.detail}


def voice_job(ctx, payload):
    draft = deepcopy(payload["draft"])
    # Recovery after committing the draft but before the runner marked the job successful.
    repair = None
    with tx() as db:
        for row in db.execute("SELECT body FROM revisions WHERE project=? AND rev>? ORDER BY rev", (ctx.project_id, payload["base_rev"])):
            saved = json.loads(row[0])
            if saved.get("voice_job_id") == ctx.job_id:
                from worker.media import sha
                voices = [a for a in saved["assets"] if a["id"] in {s.get("voice_asset_id") for s in saved["segments"]}]
                if all((ctx.root/a["path"]).is_file() and sha(ctx.root/a["path"]) == a["sha256"] for a in voices):
                    db.execute("UPDATE artifacts SET ready=1 WHERE project=? AND job=?", (ctx.project_id, ctx.job_id))
                    return dict(revision=saved["revision"], diagnostics=saved["diagnostics"], recovered=True)
                repair = saved
                break
        if repair is None:
            current_draft(db, ctx.project_id, payload["base_rev"])
    if repair is not None:
        draft = deepcopy(repair)
    if payload.get("evidence_hash") and repair is None:
        current = get_analysis_evidence(ctx.project_id)
        if ledger_hash(current) != payload["evidence_hash"]:
            raise Problem(409, "STALE_EVIDENCE")
    settings = payload.get("tts", draft.get("generation", {}).get("tts", {}))
    engine = WindowsSpeech(ctx.root / "segments", **settings)
    assets = {a["id"]: a for a in draft["assets"]}
    generated, reused, published = [], [], []
    for s in draft["segments"]:
        if s["mode"] != "narration":
            continue
        voice = segment_voice(ctx, s, engine, assets[s["asset_id"]]["sha256"])
        # At most two rewrites. A user edit is never shortened automatically.
        attempts = 0
        for shorter in s.get("shorter_texts", [])[:2]:
            if voice["duration_ms"] <= s["source_out_ms"]-s["source_in_ms"] or s.get("text_origin") == "manual":
                break
            if not shorter.strip() or shorter == s["text"]:
                continue
            s["text"] = shorter
            voice = segment_voice(ctx, s, engine, assets[s["asset_id"]]["sha256"])
            attempts += 1
        aid = "voice-" + voice["key"]
        s.update(voice_asset_id=aid, voice_duration_ms=voice["duration_ms"], cues=voice["cues"],
                 tts_key=voice["key"], tts=voice["engine"], automatic_rewrites=attempts)
        (reused if voice["reused"] else generated).append(s["segment_id"])
        assets[aid] = dict(id=aid, kind="voice", path=voice["path"].relative_to(ctx.root).as_posix(),
                           sha256=voice["sha256"], duration_ms=voice["duration_ms"])
        published.append((aid, voice))
    draft["assets"] = list(assets.values())
    # Only use known sentence/action ends to shorten excessive automatic picture holds.
    if ctx.kind == "compose" and repair is None:
        converge_cuts(draft)
    draft.update(parent_revision=payload["base_rev"], revision=payload["base_rev"]+1, voice_job_id=ctx.job_id)
    draft["diagnostics"] = diagnose(draft)
    draft["speech_result"] = dict(generated_segment_ids=generated, reused_segment_ids=reused, engine=engine.info)
    with tx(True) as db:
        ctx.guard(db)
        if repair is None:
            current_draft(db, ctx.project_id, payload["base_rev"])
        if payload.get("evidence_hash") and repair is None:
            active = db.execute("SELECT id FROM analyses WHERE project=? AND active=1", (ctx.project_id,)).fetchone()
            evidence = draft["generation"]["evidence"]
            record = db.execute("SELECT body FROM analysis_events WHERE analysis_id=?", (evidence["analysis_id"],)).fetchone()
            if not active or active[0] != evidence["analysis_id"] or not record:
                raise Problem(409, "STALE_EVIDENCE")
            stored = json.loads(record[0])
            if stored["events"] != evidence["events"] or stored["evidence"] != evidence["evidence"]:
                raise Problem(409, "STALE_EVIDENCE")
        for index, (aid, voice) in enumerate(published):
            previous = db.execute("SELECT job FROM artifacts WHERE project=? AND id=?", (ctx.project_id, aid)).fetchone()
            if not previous or previous[0] == ctx.job_id:
                ctx.record(db, aid, voice["path"], voice["sha256"],
                           dict(kind="voice", duration_ms=voice["duration_ms"], tts=voice["engine"]),
                           index+1, len(published), "segments")
            else:
                # The content address is shared with the job that originally made it.
                db.execute("UPDATE artifacts SET ready=1,sha256=? WHERE project=? AND id=?",
                           (voice["sha256"], ctx.project_id, aid))
        if repair is None:
            save_draft(db, ctx.project_id, draft)
    return dict(revision=draft["revision"], diagnostics=draft["diagnostics"], **draft["speech_result"])


def converge_cuts(draft):
    from analysis.events import segment_boxes_for_interval
    ledger = draft.get("generation", {}).get("evidence", {})
    prune_subplots(draft)
    # Underlength drafts have exhausted the selected evidence: no invented padding.
    for _ in range(2):
        report = diagnose(draft)
        if report["joined_ms"] <= 527956:
            break
        for s in reversed(draft["segments"]):
            if s["mode"] != "narration" or s.get("text_origin") == "manual":
                continue
            safe_ends = sorted({e["source_out_ms"] for e in ledger.get("evidence", [])
                                if e["evidence_id"] in s.get("evidence_ids", [])
                                and e["kind"] in {"asr", "ocr_subtitle"}
                                and s["source_in_ms"]+s.get("voice_duration_ms", 0) <= e["source_out_ms"] < s["source_out_ms"]})
            if safe_ends:
                s["source_out_ms"] = safe_ends[-1]
                s["boxes"] = segment_boxes_for_interval(ledger.get("subtitle_tracks", []), s["asset_id"], s["source_in_ms"], s["source_out_ms"])
            if diagnose(draft)["joined_ms"] <= 527956:
                break


def prune_subplots(draft):
    """Repair oversized automatic drafts without removing editorial decisions.

    Needed events include the cliffhanger's transitive prerequisites and every
    original/manual segment. Dependent optional segments leave together.
    """
    generation = draft.get("generation", {})
    if not generation.get("writer", "").startswith("evidence-extractive"):
        return
    ledger = generation["evidence"]
    seeds = {eid for s in draft["segments"]
             if s["role"] != "body" or s["mode"] == "original" or s.get("text_origin") == "manual"
             for eid in s.get("event_ids", [])}
    protected = prerequisite_closure(ordered_events(ledger), seeds)
    while diagnose(draft)["joined_ms"] > 527956:
        segments = draft["segments"]
        optional = [s for s in segments if s.get("event_ids") and not protected.intersection(s["event_ids"])]
        choices = []
        for candidate in optional:
            dropping = set(candidate["event_ids"])
            while True:
                dependents = {eid for s in optional if dropping.intersection(s.get("prerequisite_event_ids", [])) for eid in s["event_ids"]}
                if dependents <= dropping:
                    break
                dropping |= dependents
            removed = [s for s in optional if dropping.intersection(s["event_ids"])]
            length = sum(s["source_out_ms"]-s["source_in_ms"] for s in removed)
            remaining = diagnose(draft)["joined_ms"] - length
            if remaining >= 132044:
                choices.append((max(remaining-527956, 0), length, candidate["segment_id"], removed))
        if not choices:
            break
        removed = min(choices, key=lambda c: c[:3])[-1]
        removed_ids = {s["segment_id"] for s in removed}
        draft["segments"] = [s for s in segments if s["segment_id"] not in removed_ids]
        generation.setdefault("omitted_segment_ids", []).extend(s["segment_id"] for s in removed)
