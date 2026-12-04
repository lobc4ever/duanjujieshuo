from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.drafts import Edit, apply
from api.store import Problem
from timeline.diagnostics import diagnose
from timeline.speech import segment_voice, write_wave
from timeline.writing import automatic_plan, resolve_plan, WrittenPlan
from story_budget_fixture import review_ledger


def ledger(length=30000):
    events, evidence = [], []
    for i, observation in enumerate(["女子走进房间。", "女子拿起桌上的信封。", "女子展开信纸。", "女子走到房门前。", "门外出现一个人影，来者是谁？"]):
        eid, proof = f"e{i}", f"v{i}"
        evidence.append(dict(evidence_id=proof, kind="vision", text=observation, asset_id="ep1",
                             source_in_ms=i*length, source_out_ms=(i+1)*length))
        events.append(dict(event_id=eid, episode=1, asset_id="ep1", source_in_ms=i*length,
                           source_out_ms=(i+1)*length, evidence_ids=[proof], characters=["女子"],
                           prerequisite_event_ids=[f"e{i-1}"] if i else [], visual_observation=observation,
                           dialogue="", has_dialogue=False, needs_review=False,
                           unresolved_question="来者是谁？" if i == 4 else None, scores={"total": i/10}))
    return dict(analysis_id="analysis", input_hash="fingerprint", events=events, evidence=evidence, subtitle_tracks=[])


def draft(style="平实", length=30000):
    data = ledger(length)
    plan = automatic_plan(data, style, 0)
    result = dict(segments=resolve_plan(plan, data), assets=[], config={}, revision=1,
                  generation=dict(evidence=data, cliffhanger_event_id="e4"))
    for s in result["segments"]:
        if s["mode"] == "narration":
            s.update(voice_asset_id="voice", voice_duration_ms=4000,
                     cues=[dict(start_ms=0, end_ms=4000, text=s["text"])])
    return result


@pytest.mark.parametrize("style", ["悬疑", "爽感", "平实", "平实复盘"])
def test_presets_trace_every_segment_and_keep_unresolved_ending(style):
    d = draft(style)
    assert diagnose(d)["exportable"]
    assert d["segments"][0]["mode"] == "original"
    assert any(s["mode"] == "original" and s["role"] == "body" for s in d["segments"])
    for s in d["segments"]:
        i = int(s["event_ids"][0][1:])
        assert s["source_in_ms"] == i*30000
        assert s["source_out_ms"] == (i+1)*30000


def test_custom_writer_schema_and_no_foreign_evidence():
    data = ledger()
    raw = automatic_plan(data, "平实", 0).model_dump()
    raw["style"] = "冷静、短句、不使用感叹号"
    raw["segments"][-1]["text"] = "门外有人。是谁，还不知道。"
    assert resolve_plan(WrittenPlan.model_validate(raw), data)[-1]["text"] == raw["segments"][-1]["text"]
    raw["segments"][-1]["evidence_ids"] = ["v0"]
    with pytest.raises(Problem, match="FOREIGN_EVIDENCE"):
        resolve_plan(WrittenPlan.model_validate(raw), data)


@pytest.mark.parametrize("mutation,code", [
    (lambda p: p.update(evidence_hash="old"), "STALE_EVIDENCE"),
    (lambda p: p["segments"].pop(2), "MISSING_PREREQUISITE"),
    (lambda p: p["segments"][2].update(characters=["张三"]), "UNKNOWN_CHARACTER"),
    (lambda p: p["segments"][0].update(mode="narration", text="开场"), "FIRST_EPISODE_OPENING_REQUIRED"),
])
def test_rejects_stale_invented_and_missing_context(mutation, code):
    data = ledger()
    raw = automatic_plan(data, "平实", 0).model_dump()
    mutation(raw)
    with pytest.raises(Problem, match=code):
        resolve_plan(WrittenPlan.model_validate(raw), data)


def test_spoiler_boundary_and_uncertain_evidence():
    data = ledger()
    plan = automatic_plan(data, "平实", 0)
    plan.cliffhanger_event_id = "e2"
    data["events"][2]["unresolved_question"] = "信里写了什么？"
    from timeline.writing import ledger_hash
    plan.evidence_hash = ledger_hash(data)
    with pytest.raises(Problem, match="SPOILER_BOUNDARY"):
        resolve_plan(plan, data)
    data["events"][1]["needs_review"] = True
    with pytest.raises(Problem, match="EVIDENCE_REVIEW_REQUIRED"):
        resolve_plan(automatic_plan(data, "平实", 0), data)


def test_manual_text_not_truncated_and_specific_overage():
    d = draft()
    sid = d["segments"][2]["segment_id"]
    text = "这是必须保留的人工文案。"*100
    updated = apply(d, Edit(base_rev=1, operations=[dict(op="replace_text", segment_id=sid, text=text)]), {"ep1": 150000})
    s = updated["segments"][2]
    assert s["text"] == text and s["text_origin"] == "manual"
    assert "voice_asset_id" not in s and "cues" not in s
    s.update(voice_asset_id="voice2", voice_duration_ms=42000, cues=[dict(start_ms=0, end_ms=42000, text=text)])
    issue = next(e for e in diagnose(updated)["issues"] if e["code"] == "VOICE_TOO_LONG")
    assert issue["segment_id"] == sid and issue["adjust_seconds"] == 12 and issue["manual"]
    assert updated["segments"][3]["voice_asset_id"] == d["segments"][3]["voice_asset_id"]


def test_budget_tail_offsets_and_edit_dependency_diagnostics():
    d = draft()
    d["assets"] = [dict(id="outro", duration_ms=12000)]
    d["outro"] = dict(asset_id="outro")
    report = diagnose(d)
    assert report["body_ms"] == 150000 and report["outro_ms"] == 12000
    assert report["estimated_final_ms"] == 147273
    d["segments"][2], d["segments"][3] = d["segments"][3], d["segments"][2]
    bad = next(e for e in diagnose(d)["issues"] if e["code"] == "MISSING_PREREQUISITE")
    assert bad["related_segment_ids"] == ["s-e2"]
    short = diagnose(draft(length=1000))
    issue = next(e for e in short["issues"] if e["code"] == "DURATION_TOO_SHORT")
    assert issue["adjust_ms"] == 127044 and len(issue["adjustments"]) == 5
    long = diagnose(draft(length=120000))
    assert any(e["code"] == "DURATION_TOO_LONG" and e["adjust_ms"] == 72044 for e in long["issues"])


def test_sentence_cache_edit_reuses_other_sentence_and_repairs_damage(tmp_path):
    class Engine:
        info = {"test": "deterministic-pcm", "version": 1}
        calls = []
        def synthesize(self, text, path):
            self.calls.append(text)
            write_wave(path, b"\x01\x00" * (len(text)*4800))
    engine = Engine()
    ctx = SimpleNamespace(root=tmp_path, owner="owner", check=lambda: None)
    s = dict(segment_id="s1", text="第一句。第二句。", evidence_ids=["v1"])
    first = segment_voice(ctx, s, engine, "source")
    assert len(engine.calls) == 2
    assert segment_voice(ctx, s, engine, "source")["reused"]
    changed = segment_voice(ctx, {**s, "text": "改了第一句。第二句。"}, engine, "source")
    assert len(engine.calls) == 3 and changed["key"] != first["key"]
    assert changed["cues"][0]["end_ms"] == changed["cues"][1]["start_ms"]
    changed["path"].write_bytes(b"corrupt")
    repaired = segment_voice(ctx, {**s, "text": "改了第一句。第二句。"}, engine, "source")
    assert repaired["sha256"] == changed["sha256"] and len(engine.calls) == 3


def test_stale_worker_cannot_publish_over_newer_revision(tmp_path, monkeypatch):
    from api.store import initialize, tx, encode, save_draft, revision
    from timeline.jobs import queue_voice, voice_job
    from worker.runner import claim
    monkeypatch.setenv("DUANJU_HOME", str(tmp_path))
    initialize()
    original = draft()
    original.update(project_id="p", schema_version=1, parent_revision=0)
    original["assets"] = [dict(id="ep1", kind="source", path="source.mp4", sha256="fingerprint", duration_ms=150000)]
    with tx(True) as db:
        db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?)", ("p", "request", "hash", "{}", 1, "import"))
        db.execute("INSERT INTO revisions VALUES(?,?,?)", ("p", 1, encode(original)))
        queue_voice(db, "p", original)
    ctx, payload = claim()
    class Engine:
        info = {"test": "fence"}
        edited = False
        def __init__(self, *args, **kwargs):
            pass
        def synthesize(self, text, path):
            if not self.edited:
                newer = deepcopy(original)
                newer.update(revision=2, parent_revision=1)
                newer["segments"][2]["text"] = "并发人工修改，必须保留。"
                with tx(True) as db:
                    save_draft(db, "p", newer)
                self.edited = True
            write_wave(path, b"\x01\x00"*24000)
    monkeypatch.setattr("timeline.jobs.WindowsSpeech", Engine)
    with pytest.raises(Problem, match="REVISION_CONFLICT"):
        voice_job(ctx, payload)
    with tx() as db:
        assert revision(db, "p", 2)["segments"][2]["text"] == "并发人工修改，必须保留。"
        assert db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_completed_voice_job_repairs_its_audio_without_new_revision(tmp_path, monkeypatch):
    from api.store import initialize, tx, encode, revision
    from timeline.jobs import queue_voice, voice_job
    from worker.runner import claim
    monkeypatch.setenv("DUANJU_HOME", str(tmp_path))
    initialize()
    original = draft()
    original.update(project_id="p", schema_version=1, parent_revision=0)
    original["assets"] = [dict(id="ep1", kind="source", path="source.mp4", sha256="fingerprint", duration_ms=150000)]
    with tx(True) as db:
        db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?)", ("p", "request", "hash", "{}", 1, "import"))
        db.execute("INSERT INTO revisions VALUES(?,?,?)", ("p", 1, encode(original)))
        queue_voice(db, "p", original)
    ctx, payload = claim()
    class Engine:
        info = {"test": "repair"}
        def __init__(self, *args, **kwargs):
            pass
        def synthesize(self, text, path):
            write_wave(path, b"\x01\x00"*24000)
    monkeypatch.setattr("timeline.jobs.WindowsSpeech", Engine)
    result = voice_job(ctx, payload)
    assert result["revision"] == 2
    with tx() as db:
        frozen = revision(db, "p", 2)
    victim = next(a for a in frozen["assets"] if a["kind"] == "voice")
    (ctx.root/victim["path"]).write_bytes(b"corrupt")
    repaired = voice_job(ctx, payload)
    assert repaired["revision"] == 2
    from worker.media import sha
    assert sha(ctx.root/victim["path"]) == victim["sha256"]
    with tx() as db:
        assert db.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def measured_review_draft(data, plan=None):
    from timeline.writing import ledger_hash
    # No plan reproduces the former chronological-prefix output exactly.
    if plan is None:
        plan = WrittenPlan.model_validate(dict(evidence_hash=ledger_hash(data), style="平实",
            cliffhanger_event_id="e4", segments=[dict(segment_id="s-"+e["event_id"],
            event_id=e["event_id"], mode="original" if e["event_id"] in {"e0", "e1"} else "narration",
            role="opening" if e["event_id"] == "e0" else "cliffhanger" if e["event_id"] == "e4" else "body",
            text="" if e["event_id"] in {"e0", "e1"} else e["visual_observation"],
            evidence_ids=e["evidence_ids"]) for e in data["events"]]))
    d = dict(segments=resolve_plan(plan, data), assets=[], config={}, revision=1,
             generation=dict(writer="evidence-extractive-v1", evidence=data, cliffhanger_event_id="e4"))
    for s in d["segments"]:
        if s["mode"] == "narration":
            s.update(voice_asset_id="voice-"+s["segment_id"], voice_duration_ms=4000,
                     cues=[dict(start_ms=0, end_ms=4000, text=s["text"])])
    return d


@pytest.mark.parametrize("style", ["悬疑", "爽感", "平实"])
def test_three_episode_auto_plan_omits_independent_450_second_subplot(style):
    data = review_ledger()
    result = automatic_plan(data, style, 0)
    assert [s.event_id for s in result.segments] == ["e0", "e1", "e3", "e4"]
    assert [(s.mode, s.role) for s in result.segments] == [
        ("original", "opening"), ("original", "body"), ("narration", "body"), ("narration", "cliffhanger")]
    d = measured_review_draft(data, result)
    from timeline.jobs import converge_cuts
    converge_cuts(d)
    report = diagnose(d)
    assert report["exportable"] and report["body_ms"] == 180000
    assert report["estimated_final_ms"] == 163636
    assert d["segments"][-1]["event_ids"] == ["e4"]


def test_measured_convergence_repairs_old_prefix_without_changing_cliffhanger():
    from timeline.jobs import converge_cuts
    d = measured_review_draft(review_ledger())
    assert diagnose(d)["estimated_final_ms"] == 572727
    kept = {s["segment_id"]: deepcopy(s) for s in d["segments"] if s["segment_id"] != "s-e2"}
    converge_cuts(d)
    assert {s["segment_id"]: s for s in d["segments"]} == kept
    assert d["generation"]["omitted_segment_ids"] == ["s-e2"]
    assert diagnose(d)["exportable"]


@pytest.mark.parametrize("protect", ["prerequisite", "manual", "caller"])
def test_no_legal_removal_keeps_required_or_edited_events_and_diagnostics(protect):
    from timeline.jobs import converge_cuts
    data = review_ledger()
    if protect == "prerequisite":
        data["events"][3]["prerequisite_event_ids"].append("e2")
        assert len(automatic_plan(data, "平实", 0).segments) == 5
    d = measured_review_draft(data)
    if protect == "manual":
        d["segments"][2]["text_origin"] = "manual"
    elif protect == "caller":
        d["generation"]["writer"] = "caller"
    converge_cuts(d)
    assert len(d["segments"]) == 5
    issue = next(i for i in diagnose(d)["issues"] if i["code"] == "DURATION_TOO_LONG")
    assert issue["adjust_ms"] == 102044 and "s-e2" in issue["segment_ids"]
    assert {row["segment_id"] for row in issue["adjustments"]} == {"s-e0", "s-e1", "s-e2", "s-e3", "s-e4"}


def test_short_mainline_can_reintroduce_context_but_never_oversized_subplots():
    data = review_ledger()
    for ev in data["events"]:
        if ev["event_id"] != "e2":
            ev["source_out_ms"] = ev["source_in_ms"]+20000
    result = automatic_plan(data, "平实", 0)
    assert [s.event_id for s in result.segments] == ["e0", "e1", "e3", "e4"]
    assert not diagnose(measured_review_draft(data, result))["exportable"]
    data["events"][2]["source_out_ms"] = 60000
    result = automatic_plan(data, "平实", 0)
    assert len(result.segments) == 5
    assert diagnose(measured_review_draft(data, result))["exportable"]


@pytest.mark.parametrize("dependency,code", [("missing", "MISSING_PREREQUISITE"), ("e4", "STORY_ORDER")])
def test_dependency_traversal_rejects_broken_or_cyclic_graph(dependency, code):
    data = review_ledger()
    data["events"][3]["prerequisite_event_ids"] = [dependency]
    with pytest.raises(Problem, match=code):
        automatic_plan(data, "平实", 0)
