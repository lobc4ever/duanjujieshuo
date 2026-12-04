"""Reproducible local HTTP/file throughput check, explicitly not real-share acceptance.

python -m providers.baidu.verify --ffmpeg ... --ffprobe ... --work-dir ... --report ...
"""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen
import uuid

from .credentials import WindowsCredentialStore
from .download import Downloader, FFprobe, atomic_json, fingerprint
from .models import Candidate, ProviderError, ShareRef
from .provider import BaiduProvider, attach_local_files


@contextmanager
def server(path):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append({"range": self.headers.get("Range"), "if_range": self.headers.get("If-Range")})
            offset = int((self.headers.get("Range") or "bytes=0-").split("=")[1].split("-")[0])
            size = path.stat().st_size
            self.send_response(206 if offset else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size - offset))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"fixture-v1"')
            if offset:
                self.send_header("Content-Range", f"bytes {offset}-{size-1}/{size}")
            self.end_headers()
            try:
                with path.open("rb") as f:
                    f.seek(offset)
                    while chunk := f.read(1024 * 1024):
                        self.wfile.write(chunk)
            except (ConnectionResetError, BrokenPipeError):
                pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/fixture.mp4", requests
    finally:
        http.shutdown()
        http.server_close()
        thread.join()


class LocalTransport:
    def open(self, url, *, headers=None):
        return urlopen(Request(url, headers=headers or {}), timeout=10)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    # Fresh subdirectory avoids overwriting any real user input or project.
    root = args.work_dir / ("baidu-verify-" + uuid.uuid4().hex[:12])
    root.mkdir(parents=True)
    fixture = root / "第1集.mp4"
    subprocess.run([args.ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "3",
                    "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(fixture)], check=True)
    # A valid MP4 free box gives a large byte-transfer fixture without a long encode.
    with fixture.open("ab") as f:
        padding = 64 * 1024 * 1024
        f.write(padding.to_bytes(4, "big") + b"free")
        f.write(b"\0" * (padding - 8))
    probe = FFprobe(args.ffprobe)
    item = Candidate("1", fixture.name, "/fixture.mp4", fixture.stat().st_size, "fixture-identity", 1, 1)
    with server(fixture) as (url, calls):
        downloader = Downloader(LocalTransport(), probe)
        def cancel(event):
            raise ProviderError("CANCELLED", "Injected local cancellation")
        try:
            downloader.fetch(item, root / "downloads", "offline-fixture", lambda: url, cancel)
        except ProviderError as e:
            assert e.code == "CANCELLED"
        started = time.perf_counter()
        downloaded = downloader.fetch(item, root / "downloads", "offline-fixture", lambda: url)
        elapsed = time.perf_counter() - started
        assert downloaded["sha256"] == fingerprint(fixture)
        assert calls[1]["range"] == "bytes=1048576-"
        provider = BaiduProvider(None, transport=LocalTransport(), probe=probe)
        provider._download_link = lambda ref, item: url
        manifest = provider.fetch(ShareRef("offline-fixture"), [item], "offline-p17", root / "project")
        assert manifest["state"] == "ready"
        local = attach_local_files("offline-p17", root / "project", [root / "project" / manifest["files"][0]["path"]], probe=probe)
        assert local["project_id"] == "offline-p17"
    credential_check = "not_run_on_non_windows"
    if platform.system() == "Windows":
        vault = WindowsCredentialStore()
        account = "offline-self-test-" + uuid.uuid4().hex
        try:
            vault.put(account, {"access_token": "synthetic-test-only", "expires_at": 1})
            assert vault.get(account)["expires_at"] == 1
            credential_check = "write_read_delete_passed"
        finally:
            vault.delete(account)
    # Exercise the published subprocess entry point and its stdout contract.
    request = root / "request.json"
    atomic_json(request, {"project_id": "cli-p17", "text": "https://pan.baidu.com/s/1OFFLINE_EXAMPLE?pwd=abcd"})
    parsed = subprocess.run([sys.executable, "-m", "providers.baidu", "parse", "--input", str(request)],
                            capture_output=True, encoding="utf-8", check=True)
    assert "abcd" not in parsed.stdout and json.loads(parsed.stdout)["project_id"] == "cli-p17"
    second = root / "第2集.mp4"
    shutil.copyfile(fixture, second)
    atomic_json(request, {"project_id": "cli-p17", "files": [str(fixture.resolve()), str(second.resolve())]})
    imported = subprocess.run([sys.executable, "-m", "providers.baidu", "local", "--input", str(request),
                               "--project-dir", str(root / "cli-project"), "--ffprobe", args.ffprobe],
                              capture_output=True, encoding="utf-8", check=True)
    local_cli = json.loads(imported.stdout)
    assert local_cli["state"] == "ready" and len(local_cli["files"]) == 2
    cli_failure = "not_run_on_non_windows"
    if platform.system() == "Windows":
        atomic_json(request, {"project_id": "cli-p17", "text": "https://pan.baidu.com/s/1OFFLINE_EXAMPLE?pwd=abcd"})
        missing = subprocess.run([sys.executable, "-m", "providers.baidu", "resolve", "--input", str(request),
                                  "--account", "offline-missing-" + uuid.uuid4().hex, "--app-id", "123",
                                  "--project-dir", str(root / "cli-project")], capture_output=True, encoding="utf-8")
        failure = json.loads(missing.stdout)
        assert missing.returncode == 2 and failure["error"]["code"] == "AUTH_REQUIRED"
        assert len(failure["completed_assets"]) == 2
        assert "abcd" not in missing.stdout
        cli_failure = "auth_required_preserves_two_assets_passed"
    version = subprocess.run([args.ffprobe, "-version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
    report = {"schema_version": 1, "test_scope": "offline_local_http_and_synthetic_media_only",
              "platform": platform.platform(), "python": platform.python_version(), "ffprobe": version,
              "fixture_bytes": item.size, "resumed_bytes": item.size - 1048576,
              "resume_and_verify_seconds": round(elapsed, 4),
              "resume_and_verify_mib_per_second": round((item.size - 1048576) / 1024 ** 2 / elapsed, 2),
              "sha256": downloaded["sha256"], "stream_types": [s["codec_type"] for s in downloaded["media"]["streams"]],
              "duration_seconds": downloaded["media"]["duration"], "range_resume": "passed",
              "same_project_local_fallback": "passed", "windows_credential_store": credential_check,
              "cli_parse": "passed", "cli_local_two_episodes": "passed", "cli_missing_authorization": cli_failure,
              "real_open_platform_share": "pending_account_and_fixture", "real_ordinary_share": "pending_account_and_fixture",
              "disk_free_bytes": shutil.disk_usage(root).free}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(args.report, report)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
