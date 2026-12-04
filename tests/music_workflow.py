"""Exercise the live curve library, revision API and FFmpeg mix with synthetic tones."""
import argparse
import array
import json
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from api.store import token
from render.media import binary, ffmpeg, probe


def make_inputs(work):
    sources = [("source.mp4", 132, "0.4*sin(2*PI*400*t)*between(t,44,60)"),
               ("outro.mp4", 3, "0.18*sin(2*PI*1000*t)")]
    for filename, duration, signal in sources:
        ffmpeg(["-f", "lavfi", "-i", "color=c=teal:s=160x90:r=25",
                "-f", "lavfi", "-i", "aevalsrc='" + signal + "':s=48000",
                "-t", duration, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", work / filename])
    ffmpeg(["-f", "lavfi", "-i", "aevalsrc='0.16*sin(2*PI*400*t)*(1-between(t,14,20))':s=48000",
            "-t", 39, work / "voice.wav"])
    # Every sample is a generated sine wave. Frequency identifies its category in the final mix.
    samples = {"爽文": (250, 2), "喜剧": (800, 2.5), "悲情剧": (330, 3), "逆袭剧": (350, 4),
               "喜剧备选": (290, 130)}
    for name, (frequency, length) in samples.items():
        signal = f"0.21*sin(2*PI*{frequency}*t)*between(t,0.2,{length-0.2})"
        suffix = ".mp3" if name == "悲情剧" else ".m4a" if name == "逆袭剧" else ".wav"
        ffmpeg(["-f", "lavfi", "-i", "aevalsrc='" + signal + "':s=48000", "-t", length,
                work / (name + suffix)])


def frequency_level(movie, joined, frequency, duration=0.5):
    pcm = subprocess.check_output([binary("ffmpeg"), "-v", "error", "-ss", str(joined / 1.1),
                                   "-t", str(duration), "-i", str(movie), "-vn", "-ac", "1",
                                   "-ar", "8000", "-f", "f32le", "-"])
    samples = array.array("f")
    samples.frombytes(pcm)
    step = math.tau * frequency / 8000
    real = sum(x * math.cos(i * step) for i, x in enumerate(samples))
    imag = sum(x * math.sin(i * step) for i, x in enumerate(samples))
    return 20 * math.log10(max(1e-8, 2 * math.hypot(real, imag) / len(samples)))


def audio_hash(movie):
    return subprocess.check_output([binary("ffmpeg"), "-v", "error", "-i", str(movie), "-map", "0:a:0",
                                    "-c", "copy", "-f", "hash", "-hash", "sha256", "-"]).strip()


def verify(work):
    work.mkdir(parents=True)
    make_inputs(work)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    os.environ.update(DUANJU_HOME=str(work / "data"), DUANJU_PORT=str(port))
    base = f"http://127.0.0.1:{port}"
    secret = None

    def api(path, method="GET", body=None, headers=None, expected=200):
        extra = dict(headers or {})
        if secret is not None:
            extra["Authorization"] = "Bearer " + secret
        if body is not None and not isinstance(body, bytes):
            extra["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        try:
            response = urlopen(Request(base + path, data=body, method=method, headers=extra), timeout=120)
        except HTTPError as exc:
            response = exc
        with response:
            data = response.read()
            content = json.loads(data) if response.headers.get_content_type() == "application/json" else data
            assert response.status == expected, (method, path, response.status, content[:200] if isinstance(content, bytes) else content)
            return content

    def start(log):
        process = subprocess.Popen([sys.executable, "-m", "api.service"], stdout=log, stderr=log)
        deadline = time.monotonic() + 15
        try:
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    api("/health?challenge=" + "0" * 32)
                    return process
                except URLError:
                    time.sleep(.2)
            raise RuntimeError("Service failed to start. See service.log.")
        except BaseException:
            process.kill()
            process.wait()
            raise

    def wait(job):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            state = api("/jobs/" + job)
            if state["state"] == "succeeded":
                return state["result"]
            assert state["state"] in {"queued", "running"}, state
            time.sleep(.3)
        raise RuntimeError("Job did not finish: " + job)

    def upload(name, category, path):
        return api("/music/library/" + quote(category) + "/tracks", "POST", path.read_bytes(),
                   {"X-Music-Filename": quote(name)})

    with (work / "service.log").open("w", encoding="utf-8") as log:
        process = start(log)
        try:
            assert api("/music/library", expected=401)["code"] == "SESSION_REQUIRED"
            assert "配乐与混音" in api("/workbench/music").decode()
            assert api("/workbench/music.js")
            secret = token()
            created = api("/projects", "POST", {
                "request_id": "music-workflow", "source": {"files": [str(work / "source.mp4")]},
                "voice_files": {"voice-1": str(work / "voice.wav")}, "outro_path": str(work / "outro.mp4")
            }, expected=202)
            pid = created["project_id"]
            project = "/projects/" + pid
            wait(created["job_id"])
            assert api(project + "/music", "PUT", {"mode": "auto", "category": "喜剧", "base_rev": 0},
                       expected=422)["code"] == "MUSIC_CATEGORY_EMPTY"
            tracks = {}
            for group in ("爽文", "喜剧", "悲情剧", "逆袭剧"):
                path = next(work.glob(group + ".*"))
                result = upload(path.name, group, path)
                assert not result["duplicate"]
                tracks[group] = result["track"]
            short = tracks["喜剧"]
            assert upload("重复.wav", "喜剧", work / "喜剧.wav")["duplicate"]
            assert 180 <= short["usable_start_ms"] <= 220 and 2280 <= short["usable_end_ms"] <= 2320, short
            assert api(short["preview_url"], headers={"Range": "bytes=0-127"}, expected=206)[4:8] == b"ftyp"
            long = upload("喜剧备选.wav", "喜剧", work / "喜剧备选.wav")["track"]
            assert [len(group["tracks"]) for group in api("/music/library")["categories"]] == [1, 2, 1, 1]

            opening = {"segment_id": "open", "asset_id": "ep0001", "source_in_ms": 0, "source_out_ms": 4000}
            first = api(project + "/draft", "PATCH", {"base_rev": 0, "operations": [{"op": "add", "segment": opening}]})
            preview_path = project + "/music/previews"
            result = wait(api(preview_path, "POST", {"revision": first["revision"]}, expected=202)["job_id"])
            assert result["measured_duration_ms"] < 10000
            narration = {"segment_id": "voice", "asset_id": "ep0001", "mode": "narration", "source_in_ms": 4000,
                         "source_out_ms": 44000, "voice_asset_id": "voice-1",
                         "cues": [{"start_ms": 1000, "end_ms": 3500, "text": "混音测试"}]}
            original = {"segment_id": "original", "asset_id": "ep0001", "source_in_ms": 44000,
                        "source_out_ms": 132000}
            api(project + "/draft", "PATCH", {"base_rev": 1,
                "operations": [{"op": "add", "segment": s} for s in (narration, original)]})
            ranked = api(project + "/music", "PUT", {"mode": "auto", "mood": "轻松", "base_rev": 2})
            assert ranked["music_selection"]["track_id"] == long["id"]
            assert api(project + "/music", "PUT", {"mode": "none", "base_rev": 2},
                       expected=409)["code"] == "REVISION_CONFLICT"
            pinned = api(project + "/music", "PUT", {"mode": "next", "base_rev": 3,
                         "settings": {"fade_out_ms": 1000, "duck_ratio": 4, "duck_threshold": .06}})
            assert pinned["music_selection"]["track_id"] == short["id"]
            rev = pinned["revision"]
            preview = api(preview_path, "POST", {"revision": rev}, expected=202)["job_id"]
            assert api(preview_path, "POST", {"revision": rev}, expected=202)["job_id"] == preview
            edited = api(project + "/draft", "PATCH", {"base_rev": rev,
                "operations": [{"op": "set_source", "segment_id": "original", "asset_id": "ep0001",
                                "source_in_ms": 44000, "source_out_ms": 132000}]})
            assert pinned["bgm"] == edited["bgm"] and pinned["assets"] == edited["assets"]
            manual = api(project + "/music", "PUT", {"mode": "manual", "category": "悲情剧",
                         "track_id": tracks["悲情剧"]["id"], "base_rev": edited["revision"],
                         "settings": {"gain_db": -2.5}})
            assert manual["bgm"]["gain_db"] == -2.5
            none = api(project + "/music", "PUT", {"mode": "none", "base_rev": manual["revision"]})
            assert none["bgm"] is None and none["music_selection"] == {"mode": "none"}
            assert all(asset["kind"] != "bgm" for asset in none["assets"])

            clip = wait(preview)
            release = wait(api(project + "/exports", "POST", {"revision": rev,
                           "music_revision": pinned["music_revision"]}, expected=202)["job_id"])
            root = work / "data" / "projects" / pid
            movie = root / release["mp4"]
            assert audio_hash(root / clip["mp4"]) == audio_hash(movie)
            assert api(clip["preview_url"], headers={"Range": "bytes=0-31"}, expected=206)
            saved = json.loads((root / release["draft_json"]).read_text(encoding="utf-8"))
            assert saved["revision"] == rev and saved["bgm"] == pinned["bgm"] | {"start_ms": 4000}
            assert saved["assets"][saved["bgm"]["asset_id"]]["sha256"] == short["id"]
            assert abs(float(probe(movie)["format"]["duration"]) - 135 / 1.1) < .04
            voice_minus_bgm = frequency_level(movie, 10, 400) - frequency_level(movie, 10, 800)
            bgm_reduction = frequency_level(movie, 71, 800) - frequency_level(movie, 49, 800)
            assert 1.7 <= voice_minus_bgm <= 4.3, voice_minus_bgm
            assert bgm_reduction >= 4.0, bgm_reduction
            assert frequency_level(movie, 2, 800) < -55
            assert all(frequency_level(movie, point, 800) > -38 for point in (20, 71, 101, 129))
            assert frequency_level(movie, 133, 800) < -60 and frequency_level(movie, 133, 1000) > -28
            assert frequency_level(movie, 131.72, 800, .15) < frequency_level(movie, 129, 800) - 7
            evidence = dict(
                synthetic_samples="FFmpeg sine tones, with lead/trailing silence in each music track",
                preview_and_export_aac_sha256=audio_hash(movie).decode(),
                voice_over_bgm_db=round(voice_minus_bgm, 2), original_dialogue_duck_db=round(bgm_reduction, 2),
                exported_revision=rev, current_revision=none["revision"],
                mp4_ms=release["measured_duration_ms"], applied_bgm_gain_db=release["bgm_applied_gain_db"],
                short_track_usable_ms=short["usable_end_ms"] - short["usable_start_ms"])
            api("/stop", "POST")
            assert process.wait(timeout=15) == 0
            process = start(log)
            assert api(project)["draft"] == none
            assert api(project + "/revisions/" + str(rev)) == pinned
            assert [len(group["tracks"]) for group in api("/music/library")["categories"]] == [1, 2, 1, 1]
            (work / "measurements.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
        finally:
            if process.poll() is None:
                try:
                    api("/stop", "POST")
                    process.wait(timeout=15)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, help="new directory for synthetic media and measurements")
    verify(parser.parse_args().work.resolve())
