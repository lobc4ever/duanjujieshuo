from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit


class ProviderError(Exception):
    """Only controlled messages reach logs, the CLI, or project snapshots."""

    def __init__(self, code: str, message: str, *, retryable: bool = False, details=None):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable
        self.details = details or {}

    def public(self, project_id: str) -> dict:
        return {"schema_version": 1, "project_id": project_id, "state": "needs_action",
                "error": {"code": self.code, "message": self.message,
                          "retryable": self.retryable, **self.details},
                "next_actions": ["retry_source", "attach_local_files"],
                "fallback": {"project_id": project_id, "source_type": "local",
                             "preserve_completed_assets": True}}


@dataclass(frozen=True)
class ShareRef:
    short_url: str
    extraction_code: str = field(default="", repr=False)

    @property
    def url(self):
        return "https://pan.baidu.com/s/1" + self.short_url

    def public(self):
        return {"url": self.url, "requires_code": bool(self.extraction_code)}


def parse_shares(text: str, extraction_code: str | None = None) -> list[ShareRef]:
    text = unicodedata.normalize("NFKC", text)
    matches = list(re.finditer(r"(?i)(?:https?://)?(?:pan|yun)\.baidu\.com/[^\s<>\"'，。；）)]+", text))
    if not matches:
        raise ProviderError("SHARE_LINK_REQUIRED", "请输入百度网盘分享链接。")
    if extraction_code is not None and not re.fullmatch(r"[A-Za-z0-9]{4}", extraction_code):
        raise ProviderError("INVALID_EXTRACTION_CODE", "提取码必须为四位字母或数字。")
    refs = {}
    for i, match in enumerate(matches):
        raw = match.group().rstrip(".,;!")
        u = urlsplit(raw if "://" in raw else "https://" + raw)
        # An exact host check excludes userinfo, suffix-host and port tricks.
        if u.netloc.lower() not in {"pan.baidu.com", "yun.baidu.com"}:
            continue
        q = parse_qs(u.query)
        if re.fullmatch(r"/s/1[A-Za-z0-9_-]+", u.path):
            short = u.path[4:]
        elif u.path == "/share/init" and q.get("surl"):
            short = q["surl"][0]
        else:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", short):
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        tail = text[match.end():end]
        code_match = re.search(r"(?:提取码|提取碼|密码|密碼|访问码|code)\s*[:：=]?\s*([A-Za-z0-9]{4})(?![A-Za-z0-9])", tail, re.I)
        code = extraction_code if extraction_code is not None else (q.get("pwd", [""])[0] or (code_match[1] if code_match else ""))
        if code and not re.fullmatch(r"[A-Za-z0-9]{4}", code):
            raise ProviderError("INVALID_EXTRACTION_CODE", "提取码必须为四位字母或数字。")
        if short in refs and refs[short].extraction_code and code and refs[short].extraction_code != code:
            raise ProviderError("EXTRACTION_CODE_CONFLICT", "同一分享出现不同提取码，请明确指定。")
        if short not in refs or code:
            refs[short] = ShareRef(short, code)
    if not refs:
        raise ProviderError("UNSUPPORTED_SHARE_LINK", "仅支持百度网盘个人版短链或 share/init 链接。")
    return list(refs.values())


def chinese_number(s: str) -> int:
    if s.isdigit():
        return int(s)
    digits = dict(zip("零〇一二三四五六七八九两", [0, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 2]))
    if not any(c in s for c in "十百千"):
        return int("".join(str(digits[c]) for c in s))
    total = current = 0
    for c in s:
        if c in digits:
            current = digits[c]
        elif c in "十百千":
            total += (current or 1) * {"十": 10, "百": 100, "千": 1000}[c]
            current = 0
        else:
            raise ValueError("invalid episode")
    return total + current


def episode_number(name: str) -> int | None:
    stem = unicodedata.normalize("NFKC", PurePosixPath(name).stem)
    for pattern in [r"第\s*([0-9零〇一二三四五六七八九十百千两]+)\s*[集话話]",
                    r"(?:^|[^a-z])(?:ep(?:isode)?[ _.-]*|e)(\d+)(?!\d)",
                    r"^(\d+)(?:\D|$)", r"(?:^|[ _.-])(\d+)$"]:
        m = re.search(pattern, stem, re.I)
        if m:
            return chinese_number(m[1])
    return None


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".mpg", ".mpeg"}


@dataclass(frozen=True)
class Candidate:
    file_id: str
    name: str
    path: str
    size: int
    cloud_hash: str = ""  # Baidu MD5 may be transformed: identity only, not a raw MD5.
    mtime: int = 0
    episode: int | None = None

    @classmethod
    def from_api(cls, row):
        name = str(row["server_filename"])
        result = cls(str(row["fs_id"]), name, str(row["path"]), int(row["size"]),
                     str(row.get("md5", "")), int(row.get("server_mtime", 0)), episode_number(name))
        if result.size < 0 or not re.fullmatch(r"[0-9]+", result.file_id):
            raise ProviderError("INVALID_PROVIDER_RESPONSE", "网盘返回的文件标识或大小无效。")
        return result

    def public(self):
        return asdict(self)


def order_episodes(candidates: list[Candidate], ordered_ids: list[str] | None = None) -> list[Candidate]:
    by_id = {x.file_id: x for x in candidates}
    if len(by_id) != len(candidates):
        raise ProviderError("INVALID_PROVIDER_RESPONSE", "候选清单包含重复文件标识。")
    if ordered_ids is not None:
        if not ordered_ids or len(ordered_ids) != len(set(ordered_ids)) or any(x not in by_id for x in ordered_ids):
            raise ProviderError("INVALID_SELECTION", "请按顺序提供不重复的候选文件 ID。")
        # Explicit selection is the human acknowledgement of first episode/order;
        # a subset also excludes trailers without deleting downloaded files.
        return [by_id[x] for x in ordered_ids]
    numbers = [x.episode for x in candidates]
    if not numbers:
        raise ProviderError("NO_VIDEO_FILES", "分享中没有支持的视频文件。")
    if None in numbers or 1 not in numbers or len(set(numbers)) != len(numbers):
        raise ProviderError("EPISODE_ORDER_REQUIRED", "请核对首集、重复集号或无法识别的集号，并显式提交选集顺序。",
                            details={"candidates": [x.public() for x in candidates]})
    return sorted(candidates, key=lambda x: x.episode)
