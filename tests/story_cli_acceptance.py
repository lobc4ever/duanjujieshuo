"""Windows CLI acceptance with an explicitly synthetic six-scene story.

prepare writes actual extracted frames for a caller to inspect. submit requires an
observations.json supplied after inspection (never guesses what the images show).
verify exercises installed CLI, SAPI, revision edits, restart and real MP4 export.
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

from PIL import Image, ImageDraw

from cli.main import call, connect_service
from render.media import binary, ffmpeg, probe
from timeline.speech import WindowsSpeech
from timeline.writing import automatic_plan


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def fixture(work):
    engine = WindowsSpeech(work / "speech")
    colors = ["#102040", "#ce8e30", "#154744", "#b478a0", "#253461", "#b7b047"]
    lines = ["房门开着。", "桌上放着一封信。", "信封拿起来了。", "信纸上没有字。", "门外有人。", "原来是送信的人。"]
    font = "C:/Windows/Fonts/msyh.ttc"
    from PIL import ImageFont
    title_font = ImageFont.truetype(font, 17)
    clips = []
    for i, color in enumerate(colors):
        img = Image.new("RGB", (320, 180), color)
        d = ImageDraw.Draw(img)
        d.text((10, 8), f"合成验收素材 · 镜头 {i+1}", fill="white", font=title_font)
        d.rectangle((15, 45, 70, 165), outline="#dddddd", width=3)
        d.rectangle((175, 115, 290, 125), fill="#b18c63")
        d.line((190, 125, 190, 170), fill="#b18c63", width=6)
        d.line((277, 125, 277, 170), fill="#b18c63", width=6)
        x = [100, 145, 170, 170, 100, 100][i]
        d.ellipse((x-10, 53, x+10, 73), fill="#c7e2ff")
        d.line((x, 74, x, 126), fill="#58a6ff", width=12)
        d.line((x, 124, x-15, 165), fill="#58a6ff", width=7)
        d.line((x, 124, x+15, 165), fill="#58a6ff", width=7)
        d.line((x, 85, x+35, 101), fill="#58a6ff", width=7)
        if i in (0, 1):
            d.rectangle((225, 103, 255, 115), fill="#e25353")
        if i == 2:
            d.rectangle((196, 94, 226, 109), fill="#e25353")
        if i == 3:
            d.rectangle((198, 78, 223, 108), fill="white")
            d.rectangle((235, 103, 265, 115), fill="#e25353")
        if i == 4:
            d.ellipse((30, 60, 53, 83), fill="#10131b")
            d.rectangle((31, 82, 52, 150), fill="#10131b")
        if i == 5:
            d.ellipse((30, 60, 53, 83), fill="#ffd2ad")
            d.rectangle((31, 82, 52, 150), fill="#e6b450")
            d.rectangle((53, 95, 78, 110), fill="#e25353")
        image = work / f"scene{i}.png"
        img.save(image)
        wav = work / f"scene{i}.wav"
        engine.synthesize(lines[i], wav)
        clip = work / f"scene{i}.mp4"
        ffmpeg(["-loop", "1", "-i", image, "-i", wav, "-t", "28", "-vf", "fps=25,format=yuv420p",
                "-af", "apad", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", clip])
        clips.append(clip)
    concat = work / "concat.txt"
    concat.write_text("\n".join("file '"+p.name+"'" for p in clips), encoding="ascii")
    ffmpeg(["-f", "concat", "-safe", "0", "-i", concat, "-c", "copy", work / "episode1.mp4"])
    ffmpeg(["-f", "lavfi", "-i", "color=c=black:s=320x180:r=25", "-f", "lavfi", "-i",
            "sine=frequency=600:sample_rate=48000", "-t", "8", "-c:v", "libx264", "-c:a", "aac", work / "outro.mp4"])


def main(work, phase):
    work.mkdir(parents=True, exist_ok=True)
    os.environ["DUANJU_HOME"] = str(work / "data")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        os.environ["DUANJU_PORT"] = str(sock.getsockname()[1])
    cli = str(Path(sys.executable).with_name("duanju.exe"))
    transcript = []
    def command(*args, expected=0):
        res = subprocess.run([cli, *map(str, args), "--json"], capture_output=True, encoding="utf-8", timeout=240, cwd=work)
        transcript.append(dict(args=list(map(str, args)), exit=res.returncode))
        if res.returncode != expected:
            raise AssertionError((args, res.returncode, res.stdout[-5000:], res.stderr[-3000:]))
        return json.loads(res.stdout or res.stderr)
    def api(route):
        return call("GET", route, secret=connect_service())
    try:
        if phase == "prepare":
            if not (work / "episode1.mp4").is_file():
                fixture(work)
            request = dict(request_id="story-acceptance", style="悬疑", auto_draft=True,
                           source=dict(files=[str(work / "episode1.mp4")]), outro_path=str(work / "outro.mp4"),
                           analysis_options=dict(enable_asr=False, enable_ocr=False, proxy_max_edge=320,
                                                 max_frames_per_batch=9))
            created = command("draft", "--input", write(work / "request.json", request), "--wait")
            pid = created["project_id"]
            write(work / "project.json", dict(project_id=pid))
            batch = command("vision", "next", pid, "--wait")
            shots = api(f"/projects/{pid}/analysis/shots")
            write(work / "shots.json", shots)
            montage = Image.new("RGB", (640, 180*len(shots["shots"])), "black")
            for i, shot in enumerate(shots["shots"]):
                for j, frame in enumerate([shot["frames"][0], shot["frames"][-1]]):
                    with Image.open(work / "data/projects" / pid / frame["relative_path"]) as im:
                        montage.paste(im.resize((320, 180)), (j*320, i*180))
            montage.save(work / "frames.png")
            print(json.dumps(dict(project_id=pid, shots=len(shots["shots"]), montage=str(work / "frames.png"))))
        elif phase == "submit":
            pid = json.loads((work / "project.json").read_text())["project_id"]
            observations = json.loads((work / "observations.json").read_text(encoding="utf-8"))
            while True:
                batch = command("vision", "next", pid, "--wait")
                if batch["state"] == "complete":
                    break
                items = []
                for shot in batch["shots"]:
                    item = observations[shot["shot_id"]]
                    items.append(dict(shot_id=shot["shot_id"], frame_ids=shot["frame_ids"], status="observed", **item))
                command("vision", "submit", pid, "--input", write(work / "submission.json", dict(
                    project_id=pid, batch_id=batch["batch_id"], input_hash=batch["input_hash"], shots=items)))
            deadline = time.monotonic()+240
            while True:
                status = command("status", pid)
                jobs = [j for j in status["jobs"] if j["kind"] == "compose"]
                if jobs and jobs[-1]["state"] in {"succeeded", "failed", "needs_input"}:
                    assert jobs[-1]["state"] == "succeeded", jobs[-1]
                    result = jobs[-1]["result"]
                    assert result["diagnostics"]["exportable"], result
                    break
                assert time.monotonic() < deadline, status
                time.sleep(.5)
            write(work / "automatic.json", command("status", pid))
            print(json.dumps(result, ensure_ascii=False))
        else:
            pid = json.loads((work / "project.json").read_text())["project_id"]
            before = command("status", pid)["draft"]
            first_rev = before["revision"]
            target = next(s for s in before["segments"] if s["mode"] == "narration")
            patch = write(work / "edit.json", dict(operations=[dict(op="replace_text", segment_id=target["segment_id"], text="蓝色人物站在桌边。红色信封还在桌上。")]))
            changed = command("edit", pid, "--base-rev", first_rev, "--patch", patch, "--wait")
            after = command("status", pid)["draft"]
            others = [s for s in before["segments"] if s["mode"] == "narration" and s["segment_id"] != target["segment_id"]]
            after_ids = {s["segment_id"]: s for s in after["segments"]}
            assert all(s["voice_asset_id"] == after_ids[s["segment_id"]]["voice_asset_id"] for s in others)
            assert changed["generated_segment_ids"] == [target["segment_id"]]
            command("edit", pid, "--base-rev", first_rev, "--patch", patch, expected=4)
            # Produce all presets and a caller-authored custom style against the same actual ledger.
            packet = command("writing", pid)
            styles = {}
            for style in ["爽感", "平实", "冷静、短句、不用感叹号"]:
                plan = automatic_plan(packet["evidence"], "平实" if style.startswith("冷静") else style, 8000).model_dump()
                plan["style"] = style
                if style.startswith("冷静"):
                    plan["segments"][-1]["text"] = "门里出现了黑色人影。是谁，还看不清。"
                current = command("status", pid)["revision"]
                outcome = command("compose", pid, "--base-rev", current, "--input", write(work / "plan.json", plan), "--wait")
                snap = command("status", pid)["draft"]
                assert next(s for s in snap["segments"] if s["segment_id"] == target["segment_id"])["text_origin"] == "manual"
                styles[style] = snap
            options = write(work / "render.json", dict(render_params=dict(max_edge=320, fps=25, crf=28)))
            export = command("export", pid, "--rev", first_rev, "--options", options, "--wait")
            root = work / "data/projects" / pid
            movie = root / export["mp4"]
            info = probe(movie)
            subprocess.run([binary("ffmpeg"), "-v", "error", "-i", str(movie), "-f", "null", "-"], check=True, capture_output=True)
            duration = round(float(info["format"]["duration"])*1000)
            assert 120000 <= duration <= 480000
            frozen = json.loads((root / export["draft_json"]).read_text(encoding="utf-8"))
            assert frozen["revision"] == first_rev
            assert [s["text"] for s in frozen["segments"]] == [s["text"] for s in before["segments"]]
            current = command("status", pid)["revision"]
            overlong_text = "这是一句人工输入，必须原样保留。"*20
            patch = write(work / "long.json", dict(operations=[dict(op="replace_text", segment_id=target["segment_id"], text=overlong_text)]))
            too_long = command("edit", pid, "--base-rev", current, "--patch", patch, "--wait", expected=3)
            current_status = command("status", pid)
            saved = next(s for s in current_status["draft"]["segments"] if s["segment_id"] == target["segment_id"])
            assert saved["text"] == overlong_text
            assert any(i["code"] == "VOICE_TOO_LONG" and i["segment_id"] == target["segment_id"] for i in too_long["diagnostics"]["issues"])
            command("export", pid, "--rev", current_status["revision"], "--wait", expected=3)
            command("stop")
            time.sleep(2)
            restored = command("status", pid)
            assert restored["revision"] == current_status["revision"]
            assert any(a["kind"] == "mp4" for a in restored["artifacts"])
            write(work / "styles.json", styles)
            report = dict(project_id=pid, first_revision=first_rev, latest_revision=restored["revision"],
                          measured_duration_ms=duration, export=export, edit=changed, overlong=too_long,
                          vision_inference_requests=restored["analysis"]["vision_inference_requests"],
                          unchanged_voice_segments=len(others), real_source="synthetic six-scene test, not production drama")
            write(work / "report.json", report)
            shutil.copyfile(movie, work / "sample.mp4")
            shutil.copyfile(root / export["srt"], work / "sample.srt")
            shutil.copyfile(root / export["draft_json"], work / "sample.draft.json")
            print(json.dumps(dict(duration_ms=duration, unchanged_voice_segments=len(others), report=str(work / "report.json"))))
    finally:
        write(work / (phase + "-commands.json"), transcript)
        try:
            command("stop")
        except Exception:
            pass


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("work", type=Path)
    p.add_argument("phase", choices=["prepare", "submit", "verify"])
    a = p.parse_args()
    main(a.work.resolve(), a.phase)
