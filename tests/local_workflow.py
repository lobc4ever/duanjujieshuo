"""Run against the installed duanju, ffmpeg and ffprobe executables on PATH."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

http = build_opener(ProxyHandler({}))


def render_contract_fixture(ctx, payload):
    """Exercise plugin publication using a source copy, without invoking a renderer."""
    draft = payload["draft"]
    assert draft["revision"] == ctx.revision == 1 and draft["segments"][0]["text"] == ""
    folder = ctx.root / "exports" / str(ctx.revision) / ctx.job_id
    folder.mkdir(parents=True, exist_ok=True)
    clip = draft["assets"][0]
    shutil.copyfile(ctx.root / clip["path"], folder / "source.mp4")
    (folder / "sample.srt").write_text("", encoding="utf-8")
    (folder / "draft.json").write_text(json.dumps(draft), encoding="utf-8")
    return dict(mp4=str(folder / "source.mp4"), srt=str(folder / "sample.srt"),
                draft_json=str(folder / "draft.json"), measured_duration_ms=clip["duration_ms"])


def run(root, port):
    state = root / "state"
    env = dict(os.environ, DUANJU_HOME=str(state), DUANJU_PORT=str(port))
    env["PYTHONPATH"] = os.pathsep.join([str(root), str(Path(__file__).resolve().parent)])
    origin = f"http://127.0.0.1:{port}"

    def command(*args, expected=0):
        proc = subprocess.run(["duanju", *args, "--json"], env=env, encoding="utf-8",
                              capture_output=True, timeout=45, cwd=root)
        if proc.returncode != expected:
            raise AssertionError((args, proc.returncode, proc.stdout, proc.stderr))
        return json.loads(proc.stdout or proc.stderr)

    def write(name, data):
        file = root / name
        file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(file)

    def req(path, headers=None, auth=True):
        if auth:
            with closing(sqlite3.connect(state / "state.sqlite3")) as db:
                secret = db.execute("SELECT value FROM settings WHERE key='token'").fetchone()[0]
            headers = {"Authorization": "Bearer " + secret, **(headers or {})}
        return http.open(Request(origin + path, headers=headers or {}), timeout=5)

    def stop():
        command("stop")
        for _ in range(100):
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                    if os.name == "nt":
                        log = state / "service.log"
                        # Windows releases the listening port before the process log handle.
                        log.rename(state / "stopped.log")
                        (state / "stopped.log").rename(log)
                    return
                except OSError:
                    time.sleep(.05)
        raise AssertionError("service still listening")

    episodes = root / "样片"
    episodes.mkdir()
    for episode, color in [(10, "blue"), (1, "red")]:
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=160x90:r=10",
                        "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                        str(episodes / f"第{episode}集.mp4")], check=True)
    data = {"source": {"directory": str(episodes)}, "style": "悬疑", "request_id": "two-local"}
    input_path = write("request.json", data)
    try:
        # Race cold starts and the idempotency transaction.
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: command("draft", "--input", input_path, "--wait"), range(2)))
        assert receipts[0]["job_id"] == receipts[1]["job_id"]
        pid = receipts[0]["project_id"]
        assert pid == receipts[1]["project_id"]
        route = "/projects/" + pid
        status = command("status", pid)
        assert len(status["jobs"]) == 1 and status["jobs"][0]["state"] == "succeeded"
        print(f"draft x2 -> project {pid}, job {receipts[0]['job_id']}, import count 1")
        # Exchange the browser fragment once; Range and EventSource can use the cookie.
        ticket = receipts[0]["workbench_url"].split("#")[1]
        exchange = Request(origin + "/session", method="POST",
                           headers={"Authorization": "Bearer " + ticket, "Origin": origin})
        with http.open(exchange) as res:
            cookie = res.headers["Set-Cookie"].split(";", 1)[0]
        with req(route, {"Cookie": cookie}, auth=False) as res:
            assert json.load(res)["project_id"] == pid
        try:
            http.open(exchange)
        except HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("browser sign-in link was reusable")
        conflict = command("draft", "--input", write("other.json", {**data, "style": "平实"}), expected=4)
        assert conflict["status"] == 409
        assets = status["artifacts"]
        assert [a["name"] for a in assets] == ["第1集.mp4", "第10集.mp4"]
        for a in assets:
            source = (episodes / a["name"]).read_bytes()
            with req(a["url"], {"Range": "bytes=0-63"}) as res:
                assert res.status == 206 and res.read() == source[:64]
            with req(a["url"]) as res:
                subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-frames:v", "1",
                                "-f", "null", "-"], input=res.read(), check=True)
            print(f"{a['name']} {a['duration_ms']} ms, Range 206, decoded first frame, {a['sha256'][:12]}")
        for headers, auth, code in [({}, False, 401), ({"Origin": "http://example.invalid"}, True, 403)]:
            try:
                req(route, headers, auth)
            except HTTPError as exc:
                assert exc.code == code
            else:
                raise AssertionError("invalid session accepted")
        seg = dict(segment_id="s01", asset_id=assets[0]["id"], source_in_ms=0, source_out_ms=900)
        add = write("add.json", {"operations": [{"op": "add", "segment": seg}]})
        assert command("edit", pid, "--base-rev", "0", "--patch", add)["revision"] == 1
        patch = write("edit.json", {"operations": [{"op": "replace_text", "segment_id": "s01", "text": "开场"}]})
        assert command("edit", pid, "--base-rev", "1", "--patch", patch)["revision"] == 2
        stale = command("edit", pid, "--base-rev", "1", "--patch", patch, expected=4)
        assert stale["status"] == 409 and "current_revision" in stale["response"]
        with req(route + "/events?after=" + str(status["event_watermark"])) as res:
            ids = []
            while len(ids) < 2:
                line = res.readline()
                if line.startswith(b"id:"):
                    ids.append(int(line[4:]))
            assert status["event_watermark"] < ids[0] < ids[1]
        with req(route + "/revisions/1") as res:
            assert json.load(res)["segments"][0]["text"] == ""
        pending = command("export", pid, "--rev", "1", "--wait", expected=3)
        assert pending["job"]["revision"] == 1 and pending["job"]["error"]["code"] == "HANDLER_REQUIRED"
        print("export pinned r1 while current r2; missing renderer -> needs_input")
        print(f"add r1, edit r2, stale -> 409; SSE after {status['event_watermark']} -> {ids}")
        stop()
        restarted = command("status", pid)
        assert restarted["revision"] == 2 and restarted["artifacts"] == assets
        assert restarted["draft"]["segments"][0]["text"] == "开场"
        print("service restarted; r2 and both registered artifacts recovered")
        # Simulate the persisted state left by a dead owner.
        stop()
        with closing(sqlite3.connect(state / "state.sqlite3")) as db, db:
            db.execute("UPDATE jobs SET state='running',owner='dead',lease_until=0 WHERE id=?", (receipts[0]["job_id"],))
        recovered = command("draft", "--input", input_path, "--wait")["job"]
        assert recovered["state"] == "succeeded" and recovered["attempts"] == 2
        assert command("status", pid)["artifacts"] == assets
        print("expired lease reclaimed on attempt 2; artifact IDs and SHA-256 unchanged")
        stop()
        (state / "projects" / pid / assets[0]["path"]).write_bytes(b"damaged")
        for _ in range(50):
            recovered = command("status", pid)
            job = recovered["jobs"][0]
            if job["state"] == "succeeded" and job["attempts"] == 3:
                break
            time.sleep(.1)
        else:
            raise AssertionError("damaged artifact was not restored")
        assert recovered["artifacts"] == assets
        with req(assets[0]["url"]) as res:
            assert res.read() == (episodes / assets[0]["name"]).read_bytes()
        print("damaged copy repaired from original; revision and source fingerprints preserved")
        (episodes / "第10集.mp4").rename(episodes / "预告.mp4")
        selection = command("draft", "--input", write("ambiguous.json", {**data, "request_id": "choose"}),
                            "--wait", expected=3)
        assert selection["job"]["error"]["code"] == "EPISODE_ORDER_REQUIRED"
        ordered = write("files.json", {"files": [str(episodes / "第1集.mp4")]})
        selected = command("select", selection["project_id"], "--input", ordered, "--wait")
        assert selected["job_id"] == selection["job_id"] and selected["job"]["result"]["episodes"] == 1
        print("ambiguous directory -> needs_input; explicit selection resumed same job")
        stop()
        dist = root / "fixture-1.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Name: fixture\nVersion: 1\n", encoding="utf-8")
        (dist / "entry_points.txt").write_text(
            "[duanju.jobs.v1]\nexport = local_workflow:render_contract_fixture\n", encoding="utf-8")
        result = command("retry", pending["job_id"], "--wait")["job"]
        assert result["state"] == "succeeded" and result["result"]["revision"] == 1
        registered = command("status", pid)["artifacts"]
        assert {a["kind"] for a in registered if a["revision"] == 1} == {"mp4", "srt", "draft_json"}
        print("test plugin resumed export r1; worker registered three files together; current draft r2")
    finally:
        if state.exists():
            stop()


if __name__ == "__main__":
    assert shutil.which("duanju") and shutil.which("ffmpeg") and shutil.which("ffprobe")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), port)
