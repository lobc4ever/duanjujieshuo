"""Build the Windows x64 installation kit on a Windows Python build machine."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

SOURCE = Path(__file__).resolve().parent
LOCK = json.loads((SOURCE / "resources.json").read_text(encoding="utf-8"))


def build(cache, output):
    with TemporaryDirectory() as directory:
        stage = Path(directory)
        runtime = stage / "runtime"
        bootstrap = stage / "bootstrap"
        bootstrap.mkdir()
        for key, target in (("python", runtime), ("pip", bootstrap / "pip")):
            item = LOCK[key]
            file = cache / item["file"]
            with file.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != item["sha256"]:
                    raise ValueError(f"Bad build input: {file.name}")
            with ZipFile(file) as archive:
                archive.extractall(target)
        (runtime / "python312._pth").write_text(
            "python312.zip\n.\n../components/site\n../bootstrap/pip\nimport site\n", encoding="ascii")
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-w",
                        str(bootstrap), str(SOURCE.parent)], check=True)
        compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([str(compiler), "/nologo", "/platform:x64", "/target:exe",
                        "/out:" + str(stage / "duanju.exe"), str(SOURCE / "Launcher.cs")], check=True)
        for name in ("setup.cmd", "setup.py", "doctor.py",
                     "requirements.lock", "resources.json", "README.md"):
            shutil.copyfile(SOURCE / name, stage / name)
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(stage))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cache", type=Path, help="Directory with locked Python embeddable ZIP and pip wheel")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.cache, args.output)
