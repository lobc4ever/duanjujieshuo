"""A deterministic evidence writer plus a schema for caller/model-authored prose.

Writers never supply source timestamps. They are resolved from the frozen ledger.
Free prose still needs editorial review; reference validation is not fact checking.
"""
from copy import deepcopy
from typing import Literal

from pydantic import Field

from api.drafts import Strict
from api.store import Problem, digest
from analysis.events import segment_boxes_for_interval

PRESETS = {"悬疑", "爽感", "平实", "平实复盘"}


class WrittenSegment(Strict):
    segment_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    event_id: str
    mode: Literal["original", "narration"]
    role: Literal["opening", "body", "cliffhanger"]
    text: str = Field(default="", max_length=4000)
    evidence_ids: list[str] = Field(min_length=1)
    characters: list[str] = Field(default_factory=list)
    shorter_texts: list[str] = Field(default_factory=list, max_length=2)


class WrittenPlan(Strict):
    schema_version: Literal[1] = 1
    evidence_hash: str
    style: str = Field(min_length=1, max_length=2000)
    cliffhanger_event_id: str
    segments: list[WrittenSegment] = Field(min_length=3, max_length=500)


def ledger_hash(ledger):
    return digest({k: ledger.get(k) for k in
                   ("analysis_id", "input_hash", "events", "evidence", "subtitle_tracks")})


def ordered_events(ledger):
    return sorted(ledger["events"], key=lambda e: (e["episode"], e["source_in_ms"], e["event_id"]))


def write_event(event, style):
    visual = (event.get("visual_observation") or "").strip()
    dialogue = (event.get("dialogue") or "").strip()
    parts = []
    if visual:
        parts.append(visual.rstrip("。！？；") + "。")
    if dialogue:
        parts.append("原片中的话是：" + dialogue.rstrip("。！？；") + "。")
    if not parts:
        raise Problem(422, "EVENT_HAS_NO_TEXT_EVIDENCE", event_id=event["event_id"])
    plain = "".join(parts)
    lead = {"悬疑": "留意这一幕。", "爽感": "接着看。", "平实": "", "平实复盘": ""}[style]
    return lead + plain, list(dict.fromkeys([plain, parts[0]]))


def prerequisite_closure(events, seeds):
    """Follow narrative dependencies, not every event before a source timestamp."""
    by_id = {e["event_id"]: e for e in events}
    ranks = {e["event_id"]: i for i, e in enumerate(events)}
    included, pending = set(), list(seeds)
    while pending:
        eid = pending.pop()
        if eid in included:
            continue
        ev = by_id.get(eid)
        if ev is None:
            raise Problem(422, "MISSING_PREREQUISITE", event_ids=[eid])
        for dependency in ev.get("prerequisite_event_ids", []):
            if dependency not in by_id:
                raise Problem(422, "MISSING_PREREQUISITE", event_id=eid, event_ids=[dependency])
            if ranks[dependency] >= ranks[eid]:
                raise Problem(422, "STORY_ORDER", event_id=eid, prerequisite_event_id=dependency)
            pending.append(dependency)
        included.add(eid)
    return included


def select_story(events, end, outro_ms):
    prefix = events[:end + 1]
    required = prerequisite_closure(prefix, [prefix[0]["event_id"], prefix[-1]["event_id"]])
    body = [e for e in prefix[1:-1] if e["event_id"] in required]
    # A sparse dependency graph may omit the body-original requirement. Add one
    # eligible reaction/dialogue plus its own prerequisites, never a bare clip.
    originals = body or prefix[1:-1]
    choices = []
    for original in originals:
        selected = required | prerequisite_closure(prefix, [original["event_id"]])
        total = outro_ms + sum(e["source_out_ms"]-e["source_in_ms"] for e in prefix if e["event_id"] in selected)
        choices.append((max(total-527956, 0), not original.get("has_dialogue"),
                        -original.get("scores", {}).get("conflict", 0), total, original["event_id"], selected))
    _, _, _, total, original_id, selected = min(choices, key=lambda c: c[:5])
    # If the complete main line is too short, bring back evidenced context with
    # its dependency closure. Do not retain an oversized independent subplot.
    while total < 132044:
        additions = []
        for ev in prefix[1:-1]:
            if ev["event_id"] in selected or ev.get("needs_review"):
                continue
            extra = prerequisite_closure(prefix, [ev["event_id"]]) - selected
            length = sum(e["source_out_ms"]-e["source_in_ms"] for e in prefix if e["event_id"] in extra)
            if total + length <= 527956:
                additions.append((max(132044-total-length, 0),
                                  -ev.get("scores", {}).get("mainline_relevance", 0),
                                  length, ev["event_id"], extra))
        if not additions:
            break
        _, _, length, _, extra = min(additions, key=lambda c: c[:4])
        selected |= extra
        total += length
    return [ev for ev in prefix if ev["event_id"] in selected], original_id, total


def automatic_plan(ledger, style, outro_ms):
    if style not in PRESETS:
        raise Problem(422, "CUSTOM_WRITER_REQUIRED", style=style,
                      next_action="duanju writing PROJECT --json；按返回的 schema 写稿，再 compose --input plan.json")
    events = ordered_events(ledger)
    if not events or events[0]["episode"] != 1 or events[0]["source_in_ms"] != 0:
        raise Problem(422, "FIRST_EPISODE_OPENING_REQUIRED")
    candidates = []
    for i, ev in enumerate(events):
        if i >= 2 and ev.get("unresolved_question") and not ev.get("needs_review"):
            selected, original_id, total = select_story(events, i, outro_ms)
            # Prefer a complete natural storyline in range; then the nearest candidate.
            distance = max(132044 - total, total - 527956, 0)
            candidates.append((distance, -float(ev.get("scores", {}).get("total", 0)), -i, selected, original_id))
    if not candidates:
        raise Problem(422, "CLIFFHANGER_EVIDENCE_REQUIRED", next_action="回看原片，在读帧记录中补充有证据的未决问题。")
    _, _, _, selected, original_id = min(candidates, key=lambda c: c[:3])
    segments = []
    for i, ev in enumerate(selected):
        role = "opening" if i == 0 else "cliffhanger" if i == len(selected)-1 else "body"
        mode = "original" if role == "opening" or ev["event_id"] == original_id else "narration"
        text, shorter = ("", []) if mode == "original" else write_event(ev, style)
        segments.append(WrittenSegment(segment_id="s-" + ev["event_id"], event_id=ev["event_id"],
                         mode=mode, role=role, text=text, shorter_texts=shorter,
                         evidence_ids=ev["evidence_ids"], characters=ev.get("characters", [])))
    return WrittenPlan(evidence_hash=ledger_hash(ledger), style=style,
                       cliffhanger_event_id=selected[-1]["event_id"], segments=segments)


def resolve_plan(plan, ledger):
    if plan.evidence_hash != ledger_hash(ledger):
        raise Problem(409, "STALE_EVIDENCE", current_evidence_hash=ledger_hash(ledger))
    events = {e["event_id"]: e for e in ledger["events"]}
    ledger_items = {e["evidence_id"]: e for e in ledger["evidence"]}
    ordered = ordered_events(ledger)
    ranks = {e["event_id"]: i for i, e in enumerate(ordered)}
    cliff = events.get(plan.cliffhanger_event_id)
    if not cliff or not cliff.get("unresolved_question"):
        raise Problem(422, "CLIFFHANGER_EVIDENCE_REQUIRED")
    seen, ids, segments = set(), set(), []
    for index, item in enumerate(plan.segments):
        ev = events.get(item.event_id)
        if not ev or not ev.get("evidence_ids"):
            raise Problem(422, "EVENT_NOT_FOUND", segment_id=item.segment_id, event_id=item.event_id)
        if item.segment_id in ids or item.event_id in seen:
            raise Problem(422, "DUPLICATE_STORY_EVENT", segment_id=item.segment_id)
        if ev.get("needs_review"):
            raise Problem(422, "EVIDENCE_REVIEW_REQUIRED", event_id=item.event_id, conflicts=ev.get("conflicts"))
        if ranks[item.event_id] > ranks[plan.cliffhanger_event_id]:
            raise Problem(422, "SPOILER_BOUNDARY", segment_id=item.segment_id)
        missing = set(ev.get("prerequisite_event_ids", [])) - seen
        if missing:
            raise Problem(422, "MISSING_PREREQUISITE", segment_id=item.segment_id, event_ids=sorted(missing))
        if seen and ranks[item.event_id] <= max(ranks[e] for e in seen):
            raise Problem(422, "STORY_ORDER", segment_id=item.segment_id)
        if set(item.evidence_ids) - set(ev["evidence_ids"]) or any(e not in ledger_items for e in item.evidence_ids):
            raise Problem(422, "FOREIGN_EVIDENCE", segment_id=item.segment_id)
        if set(item.characters) - set(ev.get("characters", [])):
            raise Problem(422, "UNKNOWN_CHARACTER", segment_id=item.segment_id)
        if (item.mode == "narration") != bool(item.text.strip()):
            raise Problem(422, "NARRATION_TEXT_REQUIRED", segment_id=item.segment_id)
        if index == 0:
            if ev != ordered[0] or ev["episode"] != 1 or ev["source_in_ms"] != 0 or item.mode != "original" or item.role != "opening":
                raise Problem(422, "FIRST_EPISODE_OPENING_REQUIRED")
        elif item.role == "opening":
            raise Problem(422, "DUPLICATE_OPENING")
        if item.role == "cliffhanger" and index != len(plan.segments) - 1:
            raise Problem(422, "CLIFFHANGER_MUST_BE_LAST")
        s = dict(segment_id=item.segment_id, event_ids=[item.event_id], evidence_ids=item.evidence_ids,
                 prerequisite_event_ids=ev.get("prerequisite_event_ids", []), asset_id=ev["asset_id"],
                 source_in_ms=ev["source_in_ms"], source_out_ms=ev["source_out_ms"],
                 safe_source_out_ms=ev["source_out_ms"], mode=item.mode, role=item.role, text=item.text,
                 text_origin="automatic", shorter_texts=item.shorter_texts,
                 playback=ev.get("playback", {}), voice_gain_db=0, source_gain_db=-30)
        s["boxes"] = segment_boxes_for_interval(ledger.get("subtitle_tracks", []), s["asset_id"],
                                                s["source_in_ms"], s["source_out_ms"])
        segments.append(s)
        seen.add(item.event_id)
        ids.add(item.segment_id)
    if segments[-1]["role"] != "cliffhanger" or segments[-1]["event_ids"] != [plan.cliffhanger_event_id]:
        raise Problem(422, "CLIFFHANGER_MUST_BE_LAST")
    if not any(s["mode"] == "original" and s["role"] == "body" for s in segments):
        raise Problem(422, "BODY_ORIGINAL_REQUIRED")
    if not any(s["mode"] == "narration" for s in segments):
        raise Problem(422, "NARRATION_REQUIRED")
    return segments


def evidence_snapshot(ledger):
    return deepcopy({k: ledger.get(k) for k in
                     ("analysis_id", "input_hash", "events", "evidence", "subtitle_tracks")})
