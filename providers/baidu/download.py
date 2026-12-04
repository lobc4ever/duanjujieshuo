from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from .models import Candidate, ProviderError


def atomic_json(path: Path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


def read_json(path: Path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def fingerprint(path: Path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


@contextmanager
def file_lock(path: Path):
    # Kernel-owned locks are released on crashes; lock files deliberately remain.
    f = path.open("a+b")
    try:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ProviderError("DOWNLOAD_BUSY", "此项目正在接入素材，请稍后重试。", retryable=True) from None
        yield
    finally:
        f.close()


class FFprobe:
    def __init__(self, executable="ffprobe"):
        self.executable = executable

    def __call__(self, path: Path):
        try:
            result = subprocess.run([self.executable, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                                    capture_output=True, timeout=60, check=False)
        except FileNotFoundError:
            raise ProviderError("FFPROBE_REQUIRED", "请安装 ffprobe 或通过 --ffprobe 指定位置。") from None
        except (OSError, subprocess.TimeoutExpired):
            raise ProviderError("MEDIA_PROBE_FAILED", "素材探测失败或超时，请检查本机 ffprobe。") from None
        try:
            data = json.loads(result.stdout)
            if result.returncode or not any(s.get("codec_type") == "video" for s in data["streams"]):
                raise ValueError()
            keys = {"index", "codec_name", "codec_type", "width", "height", "sample_aspect_ratio",
                    "display_aspect_ratio", "time_base", "start_pts", "start_time", "duration",
                    "r_frame_rate", "avg_frame_rate", "sample_rate", "channels"}
            streams = []
            for s in data["streams"]:
                item = {k: v for k, v in s.items() if k in keys}
                item["rotation"] = next((x["rotation"] for x in s.get("side_data_list", []) if "rotation" in x),
                                        s.get("tags", {}).get("rotate", 0))
                streams.append(item)
            return {"streams": streams, "duration": data.get("format", {}).get("duration")}
        except (ValueError, KeyError, TypeError):
            raise ProviderError("INVALID_MEDIA", "下载内容不是可探测的视频，尚未登记为可播放。") from None


class Downloader:
    def __init__(self, transport, probe=None, attempts=3):
        self.transport, self.probe, self.attempts = transport, probe or FFprobe(), attempts

    def fetch(self, item: Candidate, assets: Path, source_key: str, link, progress=None, expected_sha256=None):
        assets.mkdir(parents=True, exist_ok=True)
        identity = hashlib.sha256(json.dumps([source_key, item.public()], sort_keys=True).encode()).hexdigest()
        suffix = Path(item.name).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            suffix = ".media"
        final = assets / (identity[:24] + suffix)
        part, state, receipt = (Path(str(final) + x) for x in (".part", ".resume.json", ".verified.json"))
        with file_lock(Path(str(final) + ".lock")):
            verified = read_json(receipt)
            if final.is_file() and verified.get("identity") == identity and final.stat().st_size == item.size:
                if (fingerprint(final) == verified.get("sha256")
                        and (not expected_sha256 or expected_sha256 == verified.get("sha256"))):
                    return {"file_id": item.file_id, "name": item.name, "path": str(final), "size": item.size,
                            "sha256": verified["sha256"], "media": self.probe(final)}
            for attempt in range(self.attempts):
                saved = read_json(state)
                offset = part.stat().st_size if part.is_file() else 0
                if (saved.get("identity") != identity or not saved.get("validator") or not saved.get("range")
                        or offset >= item.size):
                    offset = 0
                if shutil.disk_usage(assets).free < item.size - offset + 1024 * 1024:
                    raise ProviderError("DISK_FULL", "目标磁盘空间不足，请释放空间后重试。")
                headers = {"Accept-Encoding": "identity"}
                if offset:
                    headers.update({"Range": f"bytes={offset}-", "If-Range": saved["validator"]})
                try:
                    with self.transport.open(link(), headers=headers) as response:
                        status, h = response.status, response.headers
                        if status == 200:
                            offset = 0  # A server ignoring Range must never be appended.
                        elif status == 206:
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", h.get("Content-Range", ""))
                            if (not match or int(match[1]) != offset or int(match[3]) != item.size
                                    or int(match[2]) != item.size - 1):
                                raise ProviderError("INVALID_RANGE_RESPONSE", "服务器续传区间与文件身份不符，请重试。")
                            if offset and h.get(saved.get("validator_header", "ETag")) != saved["validator"]:
                                atomic_json(state, {})
                                raise ProviderError("SOURCE_CHANGED", "远端文件已变化，需重新下载。", retryable=True)
                        else:
                            raise ProviderError("HTTP_ERROR", "下载未返回完整或分段内容。")
                        etag = h.get("ETag", "")
                        validator = etag if etag and not etag.startswith("W/") else h.get("Last-Modified", "")
                        length = h.get("Content-Length")
                        if length is not None and int(length) != item.size - offset:
                            raise ProviderError("SIZE_MISMATCH", "下载响应大小与候选文件不一致。")
                        if any(t in h.get("Content-Type", "").lower() for t in ("json", "text/html")):
                            raise ProviderError("INVALID_MEDIA", "服务器返回错误页面，未登记为视频。")
                        atomic_json(state, {"identity": identity, "validator": validator,
                                           "validator_header": "ETag" if validator == etag else "Last-Modified",
                                           "range": h.get("Accept-Ranges") == "bytes" or status == 206})
                        received = offset
                        with part.open("ab" if offset else "wb") as output:
                            while chunk := response.read(1024 * 1024):
                                received += len(chunk)
                                if received > item.size:
                                    atomic_json(state, {})
                                    raise ProviderError("SIZE_MISMATCH", "下载字节数超出预期，未发布文件。")
                                output.write(chunk)
                                if progress:
                                    progress({"file_id": item.file_id, "completed": received, "total": item.size, "unit": "bytes"})
                            output.flush()
                            os.fsync(output.fileno())
                        if received != item.size:
                            raise ProviderError("NETWORK_INTERRUPTED", "下载中断，已保留可恢复进度。", retryable=True)
                    break
                except (OSError, http.client.HTTPException) as e:
                    if isinstance(e, OSError) and (e.errno == errno.ENOSPC or getattr(e, "winerror", None) == 112):
                        raise ProviderError("DISK_FULL", "目标磁盘已满，保留了临时文件。") from None
                    if attempt + 1 == self.attempts:
                        raise ProviderError("NETWORK_INTERRUPTED", "下载中断，已保留可恢复进度。", retryable=True) from None
                except ProviderError as e:
                    if not e.retryable or attempt + 1 == self.attempts:
                        raise
                time.sleep(min(2 ** attempt, 4))
            sha = fingerprint(part)
            if expected_sha256 and sha != expected_sha256:
                atomic_json(state, {})
                raise ProviderError("CHECKSUM_MISMATCH", "素材指纹不匹配，未发布文件。")
            media = self.probe(part)
            os.replace(part, final)
            atomic_json(receipt, {"identity": identity, "sha256": sha})
            state.unlink(missing_ok=True)
            return {"file_id": item.file_id, "name": item.name, "path": str(final), "size": item.size,
                    "sha256": sha, "media": media}
