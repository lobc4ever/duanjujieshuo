"""Installed-CLI regression: fixed review evidence, real Windows TTS and FFmpeg.

This explicitly seeds a curated analysis fixture; it does not claim ASR/vision
quality coverage. Source import, automatic planning, speech, diagnostics and
export all run through the installed command and its supervised worker.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

from api.store import artifact_rows, digest, encode, tx, uid
from render.media import binary, ffmpeg, probe
from timeline.speech import WindowsSpeech
import timeline.writing
from worker.media import sha
from story_budget_fixture import review_ledger


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def make_sources(work):
    engine = WindowsSpeech(work / "source-speech")
    cuts = [("blue", 60), ("orange", 60), ("green", 450), ("teal", 30), ("navy", 30)]
    for i, (color, seconds) in enumerate(cuts):
        sound = work / f"source-{i}.wav"
        engine.synthesize("先看清纸片，再去门口。" if i == 1 else "预算回归测试素材。", sound)
        ffmpeg(["-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=25", "-i", sound,
                "-t", seconds, "-af", "apad", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", work / f"cut-{i}.mp4"])
    for ep, indices in enumerate([(0, 1), (2,), (3, 4)], 1):
        playlist = work / f"episode-{ep}.txt"
        playlist.write_text("\n".join(f"file 'cut-{i}.mp4'" for i in indices), encoding="ascii")
        ffmpeg(["-f", "concat", "-safe", "0", "-i", playlist, "-c", "copy", work / f"episode-{ep}.mp4"])


def seed_review_evidence(pid, required_branch):
    """Install exactly the review graph, with actual imported source fingerprints."""
    with tx(True) as db:
        assets = [a for a in artifact_rows(db, pid) if a["kind"] == "source"]
        fingerprint = digest([(a["id"], a["sha256"]) for a in assets])
        aid, jid, now = uid(), uid(), time.time()
        ledger = review_ledger(pid, aid, fingerprint)
        if required_branch:
            ledger["events"][3]["prerequisite_event_ids"].append("e2")
        db.execute("INSERT INTO jobs(id,project,kind,revision,payload,input_hash,state,result) VALUES(?,?,?,0,?,?,'succeeded',?)",
                   (jid, pid, "fixture_analysis", encode({"fixture": "three-episode-review"}), fingerprint, "{}"))
        db.execute("INSERT INTO analyses(id,project,job_id,input_hash,state,options,created_at,updated_at) VALUES(?,?,?,?,'succeeded',?,?,?)",
                   (aid, pid, jid, fingerprint, encode({"fixture": "three-episode-review"}), now, now))
        db.execute("INSERT INTO analysis_events VALUES(?,?,?,?)", (aid, pid, encode(ledger), now))
        db.execute("""INSERT INTO vision_batches(analysis_id,batch_id,project,input_hash,asset_id,asset_sha256,
                      episode,batch_order,shot_ids,state,submitted_at) VALUES(?,?,?,?,?,?,1,0,?,'submitted',?)""",
                   (aid, "fixture-reviewed", pid, fingerprint, assets[0]["id"], assets[0]["sha256"], encode([e["event_id"] for e in ledger["events"]]), now))
    return ledger


def run(work):
    work.mkdir(parents=True, exist_ok=True)
    os.environ["DUANJU_HOME"] = str(work / "data")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        os.environ["DUANJU_PORT"] = str(sock.getsockname()[1])
    command_path = Path(sys.executable).with_name("duanju.exe")
    transcript = []
    def cli(*args, expected=0):
        result = subprocess.run([str(command_path), *map(str, args), "--json"], cwd=work,
                                capture_output=True, encoding="utf-8", timeout=240)
        transcript.append(dict(args=list(map(str, args)), exit=result.returncode))
        assert result.returncode == expected, (args, result.returncode, result.stdout[-5000:], result.stderr[-3000:])
        return json.loads(result.stdout or result.stderr)
    cases = []
    try:
        make_sources(work)
        options = write(work / "render.json", dict(render_params=dict(max_edge=160, fps=25, crf=28)))
        for required in (False, True):
            request = dict(request_id="required" if required else "independent", style="平实",
                           source=dict(files=[str(work / f"episode-{ep}.mp4") for ep in (1, 2, 3)]))
            imported = cli("draft", "--input", write(work / "request.json", request), "--wait")
            pid = imported["project_id"]
            ledger = seed_review_evidence(pid, required)
            write(work / ("required-evidence.json" if required else "independent-evidence.json"), ledger)
            composed = cli("compose", pid, "--base-rev", "0", "--wait", expected=3 if required else 0)
            status = cli("status", pid)
            draft = status["draft"]
            assert composed["revision"] == draft["revision"] == 1
            selected = [s["event_ids"][0] for s in draft["segments"]]
            assert selected == (["e0", "e1", "e2", "e3", "e4"] if required else ["e0", "e1", "e3", "e4"])
            assert draft["segments"][0]["role"] == "opening" and draft["segments"][0]["mode"] == "original"
            assert draft["segments"][1]["role"] == "body" and draft["segments"][1]["mode"] == "original"
            assert draft["segments"][-1]["role"] == "cliffhanger" and draft["segments"][-1]["event_ids"] == ["e4"]
            assert draft["generation"]["writer"] == "evidence-extractive-v2"
            diagnostic = cli("diagnostics", pid, "--rev", "1", expected=3 if required else 0)
            exported = cli("export", pid, "--rev", "1", "--options", options, "--wait", expected=3 if required else 0)
            case = dict(required_branch=required, project_id=pid, selected_event_ids=selected,
                        diagnostics=diagnostic, compose=composed, export=exported)
            if required:
                issue = next(i for i in diagnostic["issues"] if i["code"] == "DURATION_TOO_LONG")
                assert issue["adjust_ms"] == 102044 and "s-e2" in issue["segment_ids"]
                assert exported["job"]["error"]["code"] == "DRAFT_NOT_EXPORTABLE"
            else:
                assert diagnostic["exportable"] and diagnostic["body_ms"] == 180000
                assert diagnostic["estimated_final_ms"] == 163636
                root = work / "data/projects" / pid
                info = probe(root / exported["mp4"])
                measured = round(float(info["format"]["duration"])*1000)
                assert 120000 <= measured <= 480000 and abs(measured-163636) <= 40
                subprocess.run([binary("ffmpeg"), "-v", "error", "-i", str(root/exported["mp4"]), "-f", "null", "-"],
                               check=True, capture_output=True, timeout=120)
                package = work / "review"
                package.mkdir()
                for key, name in [("mp4", "movie.mp4"), ("srt", "subtitles.srt"), ("draft_json", "draft.json")]:
                    shutil.copyfile(root/exported[key], package/name)
                frozen = json.loads((package/"draft.json").read_text(encoding="utf-8"))
                for asset in frozen["assets"].values():
                    original, target = root/asset["path"], package/asset["path"]
                    assert sha(original) == asset["sha256"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(original, target)
                case["measured_duration_ms"] = measured
            cases.append(case)
        report = dict(evidence_origin="fixed regression graph; not a new ASR/vision accuracy test",
                      speech="real Windows System.Speech; 4-second fake speech is only used in unit regressions",
                      installed_planner=str(timeline.writing.__file__), planner_sha256=sha(Path(timeline.writing.__file__)),
                      cases=cases, commands=transcript)
        write(work / "review/budget-report.json", report)
        print(json.dumps({"selected": cases[0]["selected_event_ids"], "measured_duration_ms": cases[0]["measured_duration_ms"],
                          "required_branch_export": cases[1]["export"]["job"]["state"], "report": str(work/"review/budget-report.json")}))
    finally:
        write(work / "commands.json", transcript)
        try:
            cli("stop")
        except Exception:
            pass


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("work", type=Path)
    run(p.parse_args().work.resolve())
