"""Exercise the installed console script using the MULTICA-86 manual media fixture."""
import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from render.fixtures.verify import frame, verify_captions
from render.media import probe
from render.timeline import Timeline


def verify(fixture, work):
    work.mkdir(parents=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, DUANJU_HOME=str(work / "data"), DUANJU_PORT=str(port))
    env.pop("PYTHONPATH", None)
    print("Installed command:", shutil.which("duanju"), flush=True)

    def cli(*args):
        print(subprocess.list2cmdline(["duanju", *args, "--json"]), flush=True)
        p = subprocess.run(["duanju", *args, "--json"], cwd=work, env=env, encoding="utf-8",
                           capture_output=True, timeout=600)
        if p.returncode:
            raise RuntimeError(p.stderr or p.stdout)
        return json.loads(p.stdout)

    def write(name, data):
        (work / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return name

    raw = json.loads((fixture / "storyboard.json").read_text(encoding="utf-8"))
    files = {aid: str(fixture / a["path"]) for aid, a in raw["assets"].items()}
    write("request.json", dict(request_id="manual-export", source={"files": [files["ep1"], files["ep2"]]},
                               voice_files={"voice-1": files["voice1"], "voice-2": files["voice2"]},
                               outro_path=files["end"]))
    ops = []
    for seg in raw["segments"]:
        seg["asset_id"] = {"ep1": "ep0001", "ep2": "ep0002"}[seg["asset_id"]]
        if seg["mode"] == "narration":
            seg["voice_asset_id"] = {"voice1": "voice-1", "voice2": "voice-2"}[seg["voice_asset_id"]]
            seg["text"] = "".join(cue["text"] for cue in seg["cues"])
        ops.append({"op": "add", "segment": seg})
    write("manual.json", {"operations": ops})
    changed = "新版文案仅用于验证版本隔离。"
    write("edit.json", {"operations": [{"op": "replace_text", "segment_id": "clue", "text": changed}]})
    write("options.json", {"render_params": raw["render"]})
    try:
        pid = cli("draft", "--input", "request.json", "--wait")["project_id"]
        first = cli("edit", pid, "--base-rev", "0", "--patch", "manual.json")
        latest = cli("edit", pid, "--base-rev", "1", "--patch", "edit.json")
        assert first["revision"] == 1 and latest["revision"] == 2
        result = cli("export", pid, "--rev", "1", "--options", "options.json", "--wait")
        assert result["revision"] == 1 and result["job"]["state"] == "succeeded"
        status = cli("status", pid)
        assert status["revision"] == 2 and status["draft"]["segments"][1]["text"] == changed
        project = work / "data" / "projects" / pid
        records = {a["kind"]: a for a in status["artifacts"] if a["revision"] == 1}
        assert set(records) == {"mp4", "srt", "draft_json"}
        for kind, row in records.items():
            assert row["id"] == result["job_id"] + "-" + kind and result[kind] == row["path"]
            with (project / row["path"]).open("rb") as f:
                assert hashlib.file_digest(f, "sha256").hexdigest() == row["sha256"]
        saved = json.loads((project / result["draft_json"]).read_text(encoding="utf-8"))
        assert saved["revision"] == 1 and saved["segments"] == first["segments"]
        assert {a["id"]: a for a in first["assets"]} == saved["assets"]
        Timeline(saved, project, 1)
        movie = project / result["mp4"]
        info = probe(movie)
        assert info["format"]["duration"] == "300.000000"
        assert [s["codec_name"] for s in info["streams"]] == ["h264", "aac"]
        assert max(frame(movie, 299.96)) > 60
        error = verify_captions(first["segments"], movie, project / result["srt"])
        evidence = dict(project_id=pid, job_id=result["job_id"], exported_revision=1, current_revision=2,
                        duration_ms=result["measured_duration_ms"], video_end_ms=result["video_end_ms"],
                        audio_end_ms=result["audio_end_ms"], narration_cues=result["narration_cues"],
                        max_burn_to_srt_ms=error, artifacts=records)
        write("measurements.json", evidence)
        with ZipFile(work / "review.zip", "w", ZIP_DEFLATED) as z:
            for k in records:
                path = project / result[k]
                z.write(path, path.name)
            for a in saved["assets"].values():
                z.write(project / a["path"], a["path"])
            z.write(work / "measurements.json", "measurements.json")
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
    finally:
        cli("stop")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("fixture", type=Path, help="directory generated by render.fixtures.generate")
    p.add_argument("work", type=Path, help="new directory for isolated service data and review.zip")
    args = p.parse_args()
    verify(args.fixture.resolve(), args.work.resolve())
