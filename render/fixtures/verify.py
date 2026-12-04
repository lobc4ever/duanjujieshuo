"""End-to-end regression against decoded frames/samples of the fixture and real ffprobe data."""
import argparse
import array
import copy
import json
import math
import subprocess
from pathlib import Path

from render import RenderError, render_snapshot
from render.media import binary, digest, ffmpeg
from render.timeline import Timeline, final_ms, srt_stamp


def checked(ok, message):
    if not ok:
        raise AssertionError(message)


def decode(movie, time, args):
    return subprocess.check_output([binary("ffmpeg"), "-v", "error", "-ss", f"{time:.6f}",
                                    "-i", str(movie), *args, "pipe:1"])


def frame(movie, time):
    return decode(movie, time, ["-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo"])


def region(image, x, y, w, h):
    return b"".join(image[row*320+x:row*320+x+w] for row in range(y, y+h))


def difference(first, second):
    checked(len(first) == len(second) > 0, "Missing frame")
    return sum(abs(a-b) for a, b in zip(first, second)) / len(first)


def tone(movie, time):
    data = array.array("h", decode(movie, time, ["-vn", "-t", "0.2", "-ac", "1", "-ar",
                                                  "48000", "-f", "s16le"]))
    crossings = sum(a <= 0 < b for a, b in zip(data, data[1:]))
    return round(crossings * 48000 / len(data)), max(map(abs, data))


def expect_error(call, text):
    try:
        call()
    except RenderError as error:
        checked(text in str(error), str(error))
    else:
        raise AssertionError(f"Expected {text}")


def verify_captions(segments, out, subtitle_path):
    # Read the external SRT independently and detect the two burnt-in transitions of
    # every sentence, including the last. The background of this fixture is static.
    captions = Path(subtitle_path).read_text(encoding="utf-8").strip().split("\n\n")
    offset = 0
    index = 0
    max_error = 0
    for seg in segments:
        for cue in seg.get("cues", []):
            start, end = [final_ms(offset+cue[k]) for k in ("start_ms", "end_ms")]
            lines = captions[index].splitlines()
            checked(lines == [str(index+1), f"{srt_stamp(start)} --> {srt_stamp(end)}", cue["text"]], "SRT content")
            for boundary, entering in ((start, True), (end, False)):
                # Find the first frame with the new subtitle state. Use a reference
                # in the same mask interval so the measurement isolates glyphs.
                anchor = frame(out, (boundary + (-240 if entering else 240))/1000)
                nearby = range(math.floor(boundary/40)-2, math.ceil(boundary/40)+3)
                def has_text(i):
                    pixels = frame(out, i/25)
                    return sum(abs(a-b) > 32 for a, b in zip(anchor, pixels)) > 30
                switch = next(i for i in nearby if has_text(i) == entering)
                error = abs(switch*40 - boundary)
                checked(error <= 40, f"Cue {index+1} boundary {boundary}: burnt at {switch*40}")
                max_error = max(max_error, error)
            index += 1
        offset += seg["source_out_ms"] - seg["source_in_ms"]

    checked(index == len(captions), "Unexpected SRT cues")
    return max_error


def verify(root):
    raw = json.loads((root/"storyboard.json").read_text(encoding="utf-8"))
    exports = root/"exports"

    def render(draft, preview=False):
        return render_snapshot(draft, project_root=root, output_root=exports,
                               revision=draft["revision"], preview=preview)

    main = render(raw)
    preview = render(raw, True)
    out = Path(main["mp4"])
    saved = json.loads(Path(main["draft_json"]).read_text(encoding="utf-8"))
    checked(render(saved) == main, "Reopening published draft did not reuse the same verified bundle")
    changed = copy.deepcopy(saved)
    changed["assets"]["voice1"]["sha256"] = "0" * 64
    expect_error(lambda: render(changed), "clue/voice1: changed fingerprint")
    expect_error(lambda: Timeline(raw, root, raw["revision"]+1), "snapshot is")
    checked(main["measured_duration_ms"] == preview["measured_duration_ms"] == 300000, "Expected 300 s")
    checked(main["narration_cues"] == 4 and main["width"] == 320 and preview["width"] == 160, "Preview canvas")
    checked(Path(main["srt"]).read_bytes() == Path(preview["srt"]).read_bytes(), "SRT differs")
    # AAC packets contain the same encoded mix, independent of canvas or container.
    def audio_hash(path):
        return subprocess.check_output([binary("ffmpeg"), "-v", "error", "-i", path, "-map", "0:a:0",
                                        "-c", "copy", "-f", "hash", "-hash", "sha256", "-"])
    checked(audio_hash(main["mp4"]) == audio_hash(preview["mp4"]), "Preview mix differs")
    native = frame(root/"assets/episode-1.mp4", 2.6)
    opening, masked, moved = (frame(out, t) for t in (0.4, 6.4, 14.0))
    original_mae = difference(native, opening)
    blur_mae = difference(region(opening, 50, 113, 40, 14), region(masked, 50, 113, 40, 14))
    tracked_mae = difference(region(moved, 70, 33, 30, 16), region(opening, 70, 33, 30, 16))
    checked(original_mae < 4 and blur_mae > 12 and tracked_mae > 12, "Original/blur/moved box")
    checked(difference(region(masked, 0, 0, 40, 20), region(opening, 0, 0, 40, 20)) < 3, "Logo changed")
    checked(difference(region(moved, 50, 113, 40, 14), region(opening, 50, 113, 40, 14)) < 4, "Old box persisted")
    rotated = frame(out, 180.0)
    checked(max(region(rotated, 10, 15, 40, 50)) < 5 and max(region(rotated, 105, 15, 30, 50)) > 60,
            "Rotated 2:1 SAR input was not fitted to a 120x180 centered picture")
    opening_hz, _ = tone(out, 1)
    outro_hz, peak = tone(out, 299.7)
    checked(abs(opening_hz - 440) < 10 and abs(outro_hz - 880) < 10 and peak > 500,
            f"Pitch/tail audio: {opening_hz}, {outro_hz}, {peak}")
    checked(max(frame(out, 299.96)) > 60, "Final video frame missing")

    max_error = verify_captions(raw["segments"], out, main["srt"])

    boundary = copy.deepcopy(raw)
    boundary.update(bgm=None, outro=None, revision=8)
    piece = dict(segment_id="boundary", mode="original", asset_id="ep1", source_in_ms=0, source_out_ms=132000)
    boundary["segments"] = [piece]
    lower = render(boundary)
    checked(lower["measured_duration_ms"] == 120000 and Path(lower["srt"]).stat().st_size == 0, "Lower bound")
    piece["source_out_ms"] -= 1
    expect_error(lambda: render(boundary), "adjust 1 ms")
    piece["source_out_ms"] += 1
    boundary["revision"] = 9
    boundary["segments"] = [dict(piece, segment_id=f"b{i}") for i in range(4)]
    boundary["segments"][-1]["source_out_ms"] = 120000
    end = root/"assets/silent-outro.mp4"
    ffmpeg(["-i", root/"assets/outro.mp4", "-an", "-c:v", "copy", end])
    boundary["assets"]["silent"] = {"path": "assets/silent-outro.mp4"}
    boundary["outro"] = {"asset_id": "silent"}
    upper = render(boundary)
    checked(upper["measured_duration_ms"] == 480000 and tone(upper["mp4"], 479.7)[1] < 4, "Upper bound/silent tail")
    boundary["segments"][-1]["source_out_ms"] += 1
    expect_error(lambda: render(boundary), "adjust 1 ms")
    return dict(sample_ms=main["measured_duration_ms"], video_end_ms=main["video_end_ms"],
                audio_end_ms=main["audio_end_ms"], max_burn_to_srt_ms=max_error,
                original_mean_pixel_error=round(original_mae, 2), masked_mean_pixel_change=round(blur_mae, 2),
                moved_mask_mean_pixel_change=round(tracked_mae, 2), opening_hz=opening_hz,
                last_outro_hz=outro_hz, bounds_ms=[lower["measured_duration_ms"], upper["measured_duration_ms"]],
                preview_aac_matches=True, revision_reopened=main["revision"], mp4_sha256=digest(out))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    print(json.dumps(verify(parser.parse_args().project.resolve()), indent=2))
