"""Generate a self-contained, redistributable test project using synthetic signals."""
import argparse
import json
import tempfile
from pathlib import Path

from render.media import duration_ms, execute, ffmpeg, probe, write_json


def video(path, pattern, length, freq=None, filters=None):
    args = ["-f", "lavfi", "-i", pattern]
    if freq:
        args += ["-f", "lavfi", "-i", f"sine=f={freq}:r=48000"]
    if filters:
        args += ["-vf", filters]
    ffmpeg([*args, "-t", str(length), "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset",
            "ultrafast", "-threads:v", "2", "-crf", "15", "-c:a", "aac", path])


def generate(root, speech=False):
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).with_name("storyboard.json")
    draft = json.loads(template.read_text(encoding="utf-8"))
    # Fine grid in the annotated bands makes local blur measurable; the logo is a control.
    video(assets/"episode-1.mp4", "smptebars=size=320x180:rate=25", 136, 440,
          "drawgrid=width=4:height=4:thickness=1:color=white@0.7,"
          "drawbox=x=8:y=6:w=20:h=12:color=red:t=fill")
    with tempfile.TemporaryDirectory(dir=root) as temp:
        work = Path(temp)
        video(work/"upright.mp4", "smptebars=size=120x160:rate=15", 126, filters="setsar=2/1")
        ffmpeg(["-display_rotation:v:0", "90", "-i", work/"upright.mp4", "-c", "copy", assets/"episode-2.mp4"])
        video(assets/"outro.mp4", "color=c=teal:s=180x180:r=25", 12, 880)
        ffmpeg(["-f", "lavfi", "-i", "sine=f=180:r=48000:d=3.7", "-c:a", "pcm_s16le", assets/"music.wav"])
        for idx, cut in enumerate(s for s in draft["segments"] if s["mode"] == "narration"):
            args, labels, filters = [], [], []
            for j, cue in enumerate(cut["cues"]):
                wav = work / f"sentence{j}.wav"
                if speech:
                    txt = work / "text.txt"
                    txt.write_text(cue["text"], encoding="utf-8")
                    execute(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", Path(__file__).with_name("speak.ps1"), txt, wav])
                else:
                    ffmpeg(["-f", "lavfi", "-i", f"sine=f={600+j*60}:r=48000:d=3", wav])
                cue["end_ms"] = cue["start_ms"] + duration_ms(probe(wav), "audio")
                args += ["-i", wav]
                filters.append(f"[{j}:a]aresample=48000,adelay={cue['start_ms']}:all=1[s{j}]")
                labels.append(f"[s{j}]")
            filters.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0")
            ffmpeg([*args, "-filter_complex", ";".join(filters), "-c:a", "pcm_s16le", assets/f"voice-{idx+1}.wav"])
    write_json(root/"storyboard.json", draft)
    return draft


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--speech", action="store_true", help="use a Windows zh-CN desktop voice")
    args = parser.parse_args()
    generate(args.project.resolve(), args.speech)
