"""Install the immutable Windows x64 release into this extracted kit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
LOCK = json.loads((ROOT / "resources.json").read_text(encoding="utf-8"))


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def acquire(cache, item):
    target = cache / item["file"]
    if target.is_file() and checksum(target) == item["sha256"]:
        return target
    with TemporaryDirectory(dir=cache) as temp:
        part = Path(temp) / "download"
        subprocess.run(["curl.exe", "--fail", "--location", "--retry", "3",
                        "--output", str(part), item["url"]], check=True)
        if checksum(part) != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch: {target.name}")
        os.replace(part, target)
    return target


def install(cache):
    cache.mkdir(parents=True, exist_ok=True)
    destination = ROOT / "components"
    if destination.is_dir():
        print("Components already installed. Run duanju.exe doctor to verify.")
        return
    if shutil.disk_usage(ROOT).free < 3 * 1024**3:
        raise OSError("Installation needs 3 GiB of free disk space")
    with TemporaryDirectory(dir=ROOT, prefix="install-") as tmp:
        stage = Path(tmp) / "components"
        stage.mkdir()
        wheels = ["--no-index", "--find-links", str(cache)] if all(
            (cache / name).is_file() for name in LOCK["wheels"]) else [
                "--index-url", "https://pypi.org/simple", "--find-links", str(cache)]
        subprocess.run([sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check",
                        "install", "--only-binary=:all:", "--no-deps", "--no-compile",
                        "--require-hashes", *wheels, "-r", str(ROOT / "requirements.lock"),
                        "--target", str(stage / "site")], check=True)
        app = next((ROOT / "bootstrap").glob("duanju-*.whl"))
        # The project wheel is pure Python and has no .data installation schemes.
        with ZipFile(app) as archive:
            archive.extractall(stage / "site")
        with ZipFile(acquire(cache, LOCK["ffmpeg"])) as archive:
            for name in ("ffmpeg.exe", "ffprobe.exe", "LICENSE"):
                member = next(p for p in archive.namelist() if p.endswith("/" + name))
                with archive.open(member) as source, (stage / name).open("wb") as output:
                    shutil.copyfileobj(source, output)
        models = stage / "asr"
        models.mkdir()
        for item in LOCK["asr"]:
            shutil.copyfile(acquire(cache, item), models / item["file"])
        # Concurrent installers publish only complete directories.
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
    print("Installed. Run duanju.exe doctor.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=ROOT / "cache")
    install(parser.parse_args().cache.resolve())
