"""The reviewer's three-episode regression ledger, with independent evidence."""


def review_ledger(project_id="p", analysis_id="analysis", input_hash="fixture"):
    definitions = [
        ("e0", 1, 0, 60000, [], "门口出现一个蓝色人物。"),
        ("e1", 1, 60000, 120000, ["e0"], "蓝色人物指向桌上的纸片。"),
        ("e2", 2, 0, 450000, [], "另一处房间中的绿色人物站在窗边。"),
        ("e3", 3, 0, 30000, ["e1"], "蓝色人物拿着纸片走到门前。"),
        ("e4", 3, 30000, 60000, ["e3"], "门后出现黑色人影，来者是谁？"),
    ]
    events, evidence = [], []
    for eid, episode, start, end, prerequisites, text in definitions:
        proof, asset = "vis-"+eid, f"ep{episode:04d}"
        evidence.append(dict(evidence_id=proof, kind="vision", source="regression_fixture",
                             asset_id=asset, episode=episode, source_in_ms=start, source_out_ms=end,
                             text=text, confidence=1.0))
        events.append(dict(event_id=eid, asset_id=asset, episode=episode,
                           source_in_ms=start, source_out_ms=end, duration_ms=end-start,
                           prerequisite_event_ids=prerequisites, evidence_ids=[proof], characters=[],
                           visual_observation=text, dialogue="先看清纸片，再去门口。" if eid == "e1" else "",
                           has_dialogue=eid == "e1", needs_review=False,
                           unresolved_question="来者是谁？" if eid == "e4" else None,
                           scores=dict(total=.8 if eid == "e4" else .5, conflict=.8 if eid == "e1" else 0),
                           playback=dict(asset_id=asset, source_in_ms=start, source_out_ms=end,
                                         artifact_url=f"/projects/{project_id}/artifacts/{asset}")))
    return dict(schema_version=1, project_id=project_id, analysis_id=analysis_id,
                input_hash=input_hash, events=events, evidence=evidence, subtitle_tracks=[], highlights=[],
                summary=dict(events=5, highlights=0, needs_review_count=0))
