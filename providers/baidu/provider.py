from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .download import Downloader, FFprobe, atomic_json, file_lock, fingerprint, read_json
from .models import Candidate, ProviderError, ShareRef, VIDEO_EXTENSIONS, order_episodes, parse_shares
from .transport import HttpTransport, trusted_url


class SourceProvider(Protocol):
    def resolve(self, text: str, extraction_code: str | None = None) -> ShareRef: ...
    def list(self, ref: ShareRef) -> list[Candidate]: ...
    def fetch(self, ref: ShareRef, candidates: list[Candidate], project_id: str, project_dir: Path,
              ordered_ids: list[str] | None = None, progress=None) -> dict: ...


class BaiduProvider:
    """Current official share API plus explicitly authorized drive-file access.

    source_kind is an acceptance-report label, never an inferred permission.
    Tokens and encrypted share passwords stay in memory / OS credential store.
    """
    def __init__(self, credentials, account="default", *, app_id="", source_kind="ordinary_share",
                 transport=None, probe=None):
        if source_kind not in {"ordinary_share", "open_platform_share", "authorized_drive"}:
            raise ProviderError("INVALID_INPUT", "未知分享来源类型。")
        self.credentials, self.account, self.app_id = credentials, account, app_id
        self.source_kind = source_kind
        self.transport = transport or HttpTransport()
        self.probe = probe or FFprobe()
        self._share_passwords = {}

    def _credential(self):
        c = self.credentials.get(self.account)
        if c.get("expires_at", 0) and float(c["expires_at"]) <= time.time():
            raise ProviderError("AUTH_EXPIRED", "授权已过期，请在本机重新授权；也可选回本地文件。")
        if not c.get("access_token"):
            raise ProviderError("AUTH_REQUIRED", "请在本机授权百度网盘账号。")
        return c

    def _api(self, path, query, form=None, *, multipart=False):
        result = self.transport.json(path, {"access_token": self._credential()["access_token"], **query}, form, multipart=multipart)
        code = int(result.get("errno", result.get("error_code", -9999)))
        if code:
            if code in {-6, 110, 111, 20016, 20017, 31045}:
                error = ProviderError("AUTH_EXPIRED", "授权失效，请重新授权或选回本地文件。")
            elif code == 13003:
                error = ProviderError("EXTRACTION_CODE_INVALID", "提取码错误，请核对后重试。")
            elif code in {13000, 13001, 13002, 13010, 13020}:
                error = ProviderError("SHARE_UNAVAILABLE", "分享已失效或文件已移除，请联系提供方。")
            elif code in {13998, 13005, 13046, 13047}:
                error = ProviderError("LOCAL_IMPORT_REQUIRED", "当前权限或文件不能直接下载，请用官方客户端取得文件后接回本项目。")
            elif code in {-10, 31190, 13077}:
                error = ProviderError("REMOTE_SPACE_FULL", "授权网盘空间不足，请清理或使用本地文件。")
            elif code in {31034, 13060, 13062, 13071}:
                error = ProviderError("PROVIDER_BUSY", "网盘暂时繁忙，请稍后重试。", retryable=True)
            else:
                error = ProviderError("PROVIDER_ERROR", "网盘请求失败，请检查应用权限或接回本地文件。")
            error.details["provider_code"] = code  # Never echo server message, raw URL, or response body.
            raise error
        return result

    def _share(self, method, ref, form, *, multipart=True, extra=None):
        if not self.app_id:
            raise ProviderError("LOCAL_IMPORT_REQUIRED", "请配置已开通分享权限的 app_id；或用官方客户端取得文件后接回本项目。")
        return self._api("/apaas/1.0/share/" + method,
                         {"product": "netdisk", "appid": self.app_id, "short_url": ref.short_url, **(extra or {})},
                         form, multipart=multipart)["data"]

    def resolve(self, text, extraction_code=None):
        refs = parse_shares(text, extraction_code)
        if len(refs) != 1:
            raise ProviderError("SHARE_SELECTION_REQUIRED", "文案包含多个分享，请选择其中一个。",
                                details={"shares": [r.public() for r in refs]})
        ref = refs[0]
        data = self._share("verify", ref, {"pwd": ref.extraction_code})
        self._share_passwords[ref.short_url] = str(data.get("spwd", ""))
        return ref

    def _spwd(self, ref):
        if ref.short_url not in self._share_passwords:
            self.resolve(ref.url, ref.extraction_code)
        return self._share_passwords[ref.short_url]

    def list(self, ref):
        spwd = self._spwd(ref)
        queue, visited, files, ids = [""], set(), [], set()
        while queue:
            directory = queue.pop(0)
            if directory in visited:
                continue
            visited.add(directory)
            if len(visited) > 10000:
                raise ProviderError("LIST_LIMIT_EXCEEDED", "目录数量过多，请选择更小的分享。")
            for page in range(1, 10001):
                data = self._share("list", ref, {"spwd": spwd, "dir": directory, "page": page,
                                                "page_size": 100, "order_by": "name", "desc_order": 0})
                rows = data["list"]
                new = 0
                for row in rows:
                    fid = str(row["fs_id"])
                    if fid in ids:
                        continue
                    ids.add(fid)
                    new += 1
                    if int(row.get("isdir", 0)):
                        queue.append(str(row["path"]))
                    elif Path(row["server_filename"]).suffix.lower() in VIDEO_EXTENSIONS:
                        files.append(Candidate.from_api(row))
                # The share root is not paginated by the official API.
                if directory in ("", "/") or len(rows) < 100:
                    break
                if not new:
                    raise ProviderError("INVALID_PROVIDER_RESPONSE", "目录分页未推进，未提交不完整清单。")
            else:
                raise ProviderError("LIST_LIMIT_EXCEEDED", "目录分页超限，请缩小分享。")
        return files

    def _download_link(self, ref, item):
        timestamp = int(time.time())
        sign = hashlib.sha256(f"{self.app_id}-{ref.short_url}-{item.file_id}-{timestamp}".encode()).hexdigest()
        data = self._share("download", ref, {"spwd": self._spwd(ref), "fsid_list": json.dumps([item.file_id]),
                                            "timestamp": timestamp}, multipart=False,
                           extra={"sign": sign, "use_traffic": 0})
        meta = data.get("file_meta", {})
        if (str(meta.get("fs_id")) != item.file_id or int(meta.get("size", -1)) != item.size
                or item.cloud_hash and meta.get("md5") != item.cloud_hash
                or item.mtime and int(meta.get("server_mtime", -1)) != item.mtime):
            raise ProviderError("SOURCE_CHANGED", "下载前文件身份已变化，请重新列集并确认。")
        url = data.get("dlink")
        if not url:
            raise ProviderError("LOCAL_IMPORT_REQUIRED", "此文件无法直取，请用官方客户端下载后接回本项目。")
        trusted_url(url)
        return url

    def fetch(self, ref, candidates, project_id, project_dir, ordered_ids=None, progress=None):
        return self._fetch(candidates, project_id, project_dir, ordered_ids, progress,
                           "baidu:" + ref.short_url, self.source_kind,
                           lambda item: self._download_link(ref, item))

    def _fetch(self, candidates, project_id, project_dir, ordered_ids, progress, source_key, origin, link):
        selected = order_episodes(candidates, ordered_ids)
        root = Path(project_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        with file_lock(root / ".source-import.lock"):
            check_project(root, project_id)
            manifest = {"schema_version": 1, "project_id": project_id, "source_type": "local",
                        "origin": origin, "state": "fetching", "files": []}
            for position, item in enumerate(selected, 1):
                asset = Downloader(self.transport, self.probe).fetch(
                    item, root / "assets", source_key,
                    lambda item=item: link(item), progress)
                asset.update({"position": position, "episode": item.episode,
                              "path": Path(asset["path"]).relative_to(root).as_posix()})
                manifest["files"].append(asset)
                atomic_json(root / "source-manifest.json", manifest)
                if progress:
                    progress({"state": "asset_ready", "project_id": project_id, "asset": asset})
            manifest["state"] = "ready"
            atomic_json(root / "source-manifest.json", manifest)
            return manifest

    def list_drive(self, directory):
        """Only a user-selected folder already saved in the authorized account."""
        if not directory.startswith("/"):
            raise ProviderError("INVALID_INPUT", "盘内目录必须以 / 开头。")
        queue, visited, files, ids = [directory], set(), [], set()
        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            if len(visited) > 10000:
                raise ProviderError("LIST_LIMIT_EXCEEDED", "目录过多，请缩小盘内目录。")
            for start in range(0, 1000000, 1000):
                rows = self._api("/rest/2.0/xpan/file", {"method": "list", "dir": current, "start": start, "limit": 1000})["list"]
                fresh = False
                for row in rows:
                    fid = str(row["fs_id"])
                    if fid in ids:
                        continue
                    ids.add(fid)
                    fresh = True
                    if int(row.get("isdir", 0)):
                        queue.append(row["path"])
                    elif Path(row["server_filename"]).suffix.lower() in VIDEO_EXTENSIONS:
                        files.append(Candidate.from_api(row))
                if len(rows) < 1000:
                    break
                if not fresh:
                    raise ProviderError("INVALID_PROVIDER_RESPONSE", "盘内目录分页未推进。")
            else:
                raise ProviderError("LIST_LIMIT_EXCEEDED", "盘内分页超限。")
        return files

    def _drive_link(self, item):
        rows = self._api("/rest/2.0/xpan/multimedia", {"method": "filemetas", "fsids": json.dumps([int(item.file_id)]), "dlink": 1})["list"]
        row = next((x for x in rows if str(x["fs_id"]) == item.file_id), {})
        if (int(row.get("size", -1)) != item.size or item.cloud_hash and row.get("md5") != item.cloud_hash
                or item.mtime and int(row.get("server_mtime", -1)) != item.mtime):
            raise ProviderError("SOURCE_CHANGED", "盘内文件已变化，请重新列集。")
        url = row.get("dlink", "")
        trusted_url(url)
        u = urlsplit(url)
        q = [(k, v) for k, v in parse_qsl(u.query) if k != "access_token"]
        q.append(("access_token", self._credential()["access_token"]))
        return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), ""))

    def fetch_drive(self, candidates, project_id, project_dir, ordered_ids=None, progress=None):
        return self._fetch(candidates, project_id, project_dir, ordered_ids, progress,
                           "drive:" + self.account, "authorized_drive", self._drive_link)


def check_project(root, project_id):
    for name in ("source-manifest.json", "source-status.json"):
        existing = read_json(root / name)
        if existing.get("project_id") and existing["project_id"] != project_id:
            raise ProviderError("PROJECT_MISMATCH", "目标目录属于其他项目，请选择当前项目目录。")


def attach_local_files(project_id, project_dir, files, *, probe=None):
    """Same-project fallback. Caller supplies an explicit order; originals remain read-only."""
    root, probe = Path(project_dir).resolve(), probe or FFprobe()
    root.mkdir(parents=True, exist_ok=True)
    if not files:
        raise ProviderError("INVALID_SELECTION", "请选择有序本地文件。")
    with file_lock(root / ".source-import.lock"):
        check_project(root, project_id)
        assets = []
        seen = set()
        for position, name in enumerate(files, 1):
            path = Path(name).resolve(strict=True)
            if not path.is_file() or path in seen:
                raise ProviderError("INVALID_SELECTION", "本地文件不存在或重复。")
            seen.add(path)
            assets.append({"position": position, "episode": position, "name": path.name,
                           "path": str(path), "size": path.stat().st_size, "sha256": fingerprint(path), "media": probe(path)})
        manifest = {"schema_version": 1, "project_id": project_id, "state": "ready",
                    "source_type": "local", "origin": "local_fallback", "files": assets}
        atomic_json(root / "source-manifest.json", manifest)
        return manifest
