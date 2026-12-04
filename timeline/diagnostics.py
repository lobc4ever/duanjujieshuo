"""One pre-speed timebase for editing, speech fit, budget and final SRT offsets."""
from fractions import Fraction


def final_ms(value):
    return round(Fraction(value * 10, 11))


def outro_duration(draft):
    outro = draft.get("outro")
    if not outro:
        return 0
    assets = {a["id"]: a for a in draft["assets"]}
    asset = assets.get(outro["asset_id"], {})
    return outro.get("source_out_ms", asset.get("duration_ms", 0)) - outro.get("source_in_ms", 0)


def diagnose(draft):
    issues, rows, position, seen, intervals = [], [], 0, {}, []
    generation = draft.get("generation", {})
    ledger = generation.get("evidence", {})
    events = {e["event_id"]: e for e in ledger.get("events", [])}
    cliff = events.get(generation.get("cliffhanger_event_id"))
    segments = draft["segments"]
    for s in segments:
        sid = s["segment_id"]
        duration = s["source_out_ms"] - s["source_in_ms"]
        voice_ms = s.get("voice_duration_ms", 0)
        if s["mode"] == "narration":
            if not s.get("voice_asset_id") or not s.get("cues"):
                issues.append(dict(code="VOICE_PENDING", segment_id=sid))
            elif voice_ms > duration:
                issues.append(dict(code="VOICE_TOO_LONG", segment_id=sid,
                                   adjust_ms=voice_ms-duration, adjust_seconds=(voice_ms-duration)/1000,
                                   manual=s.get("text_origin") == "manual",
                                   next_action="保留文案；缩短该段文案或延伸同事件内的切点。"))
        if generation:
            if not s.get("event_ids"):
                issues.append(dict(code="EVENT_REFERENCE_REQUIRED", segment_id=sid))
            for eid in s.get("event_ids", []):
                ev = events.get(eid)
                if not ev:
                    issues.append(dict(code="EVENT_NOT_FOUND", segment_id=sid, event_id=eid))
                    continue
                if ev["asset_id"] != s["asset_id"] or not ev["source_in_ms"] <= s["source_in_ms"] < s["source_out_ms"] <= ev["source_out_ms"]:
                    issues.append(dict(code="CUT_OUTSIDE_EVIDENCE", segment_id=sid, event_id=eid))
                missing = [e for e in ev.get("prerequisite_event_ids", []) if e not in seen]
                if missing:
                    related = [p["segment_id"] for p in segments if set(p.get("event_ids", [])) & set(missing)]
                    issues.append(dict(code="MISSING_PREREQUISITE", segment_id=sid, event_ids=missing,
                                       related_segment_ids=related))
                if cliff and (ev["episode"], ev["source_out_ms"]) > (cliff["episode"], cliff["source_out_ms"]):
                    issues.append(dict(code="SPOILER_BOUNDARY", segment_id=sid))
                seen[eid] = sid
            for other in intervals:
                if s["asset_id"] == other["asset_id"] and max(s["source_in_ms"], other["source_in_ms"]) < min(s["source_out_ms"], other["source_out_ms"]):
                    issues.append(dict(code="SOURCE_OVERLAP", segment_id=sid, related_segment_ids=[other["segment_id"]]))
            intervals.append(s)
        rows.append(dict(segment_id=sid, joined_start_ms=position, joined_end_ms=position+duration,
                         final_start_ms=final_ms(position), final_end_ms=final_ms(position+duration),
                         picture_duration_ms=duration, voice_duration_ms=voice_ms,
                         can_extend_ms=max(0, s.get("safe_source_out_ms", s["source_out_ms"])-s["source_out_ms"]),
                         can_shorten_ms=max(0, duration-max(voice_ms, 1000)) if s["mode"] == "narration" else 0))
        position += duration
    if generation and segments:
        first, last = segments[0], segments[-1]
        if first["role"] != "opening" or first["mode"] != "original" or first["source_in_ms"] != 0:
            issues.append(dict(code="FIRST_EPISODE_OPENING_REQUIRED", segment_id=first["segment_id"]))
        if last["role"] != "cliffhanger" or last.get("event_ids") != [generation.get("cliffhanger_event_id")]:
            issues.append(dict(code="CLIFFHANGER_MUST_BE_LAST", segment_id=last["segment_id"]))
        if not any(s["mode"] == "original" and s["role"] == "body" for s in segments):
            issues.append(dict(code="BODY_ORIGINAL_REQUIRED"))
    tail = outro_duration(draft)
    joined = position + tail
    if not 132044 <= joined <= 527956:
        delta = 132044-joined if joined < 132044 else joined-527956
        issues.append(dict(code="DURATION_TOO_SHORT" if joined < 132044 else "DURATION_TOO_LONG",
                           adjust_ms=delta, adjust_seconds=delta/1000, final_adjust_ms=final_ms(delta),
                           segment_ids=[s["segment_id"] for s in segments],
                           adjustments=[{k: row[k] for k in ("segment_id", "can_extend_ms", "can_shorten_ms")} for row in rows],
                           next_action="补充有证据的铺垫或调整切点/尾帧；不重复素材、不截断台词。"))
    return dict(exportable=bool(segments) and not issues, issues=issues, segments=rows,
                body_ms=position, outro_ms=tail, joined_ms=joined, estimated_final_ms=final_ms(joined),
                body_budget_ms={"min": max(0, 132044-tail), "max": max(0, 527956-tail)},
                speed={"numerator": 11, "denominator": 10}, frame_margin_ms=44)
