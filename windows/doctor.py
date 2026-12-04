"""Print a machine-readable readiness report without starting the service."""
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
PARTS = ROOT / "components"
LOCK = json.loads((ROOT / "resources.json").read_text(encoding="utf-8"))


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def runtime():
    require(sys.version_info[:3] == (3, 12, 10) and sys.maxsize > 2**32, "Expected CPython 3.12.10 x64")
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        name, version = line.split()[0].split("==")
        require(metadata.version(name) == version, f"{name} expected {version}")
    jobs = sorted(ep.name for ep in metadata.entry_points(group="duanju.jobs.v1"))
    require(jobs == ["analyze", "compose", "export", "mix_preview", "segment_preview", "voice"], "Missing job handler")
    from api.workbench import router
    require(any(r.path == "/workbench" for r in router.routes), "Missing workbench")
    root = PARTS / "site/api/static/workbench"
    require(all((root / p).is_file() for p in ("app.css", "app.js", "index.html")), "Missing static bundle")
    return dict(python=platform.python_version(), release=metadata.version("duanju"), jobs=jobs)


def media():
    for name, expected in LOCK["ffmpeg_files"].items():
        require(sha(PARTS / name) == expected, name + " checksum mismatch")
    tool = str(PARTS / "ffmpeg.exe")
    for table, names in (("-encoders", ("libx264", "aac")), ("-filters", ("ass", "boxblur", "atempo"))):
        listing = subprocess.check_output([tool, "-hide_banner", table], text=True, errors="replace")
        for name in names:
            require(any(len(parts) > 1 and parts[1] == name for parts in map(str.split, listing.splitlines())), name)
    return subprocess.check_output([tool, "-version"], text=True, errors="replace").splitlines()[0]


def models():
    from analysis.asr import FasterWhisperEngine
    from analysis.ocr import RapidOCREngine
    for item in LOCK["asr"]:
        require(sha(PARTS / "asr" / item["file"]) == item["sha256"], item["file"])
    for path, expected in LOCK["ocr"].items():
        require(sha(PARTS / "site" / path) == expected, path)
    FasterWhisperEngine(str(PARTS / "asr"))._load()
    RapidOCREngine()._load()
    return dict(asr="Systran/faster-whisper-small CPU int8", ocr=sorted(LOCK["ocr"]))


def speech():
    from timeline.speech import WindowsSpeech, wave_data
    with TemporaryDirectory() as temp:
        engine = WindowsSpeech(temp)
        target = Path(temp) / "check.wav"
        engine.synthesize("环境自检。", target)
        samples, _ = wave_data(target)
        return dict(voice=engine.info["voice"], samples=samples)


def font():
    item = LOCK["font"]
    path = Path(os.environ["WINDIR"]) / "Fonts" / item["file"]
    actual = sha(path)
    return dict(family=item["family"], sha256=actual, matches_target_build=actual == item["target_sha256"])


def storage():
    from api.store import home
    directory = home()
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        (Path(temp) / "probe").write_bytes(b"ok")
    free = shutil.disk_usage(directory).free
    require(free >= 1024**3, "Less than 1 GiB in project store")
    return dict(free_bytes=free, project_home=str(directory))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    report = {"system": platform.platform(), "source": "local files", "cloud_credentials": "deferred in v1"}
    checks = {}
    for check in (runtime, media, models, speech, font, storage):
        try:
            checks[check.__name__] = dict(ok=True, detail=check())
        except Exception as err:
            checks[check.__name__] = dict(ok=False, error=f"{type(err).__name__}: {err}")
    report["checks"] = checks
    report["ok"] = all(result["ok"] for result in checks.values())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
