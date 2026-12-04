"""Prepare a continuous music bed and calibrate its gain in active narration windows."""
import math
import wave

from .media import ffmpeg, seconds
from .timeline import require


def copy_frames(src, dst, start, count):
    src.setpos(start)
    while count:
        block = src.readframes(min(48000, count))
        require(block, "Unexpected end of PCM music")
        dst.writeframesraw(block)
        count -= len(block) // 4


def music_bed(plan, work):
    music = plan.music
    needed = (plan.body - plan.music_start) * 48
    if not needed:
        return False
    ffmpeg(["-i", plan.paths[music["asset_id"]], "-map", "0:a:0", "-vn", "-ac", "2", "-ar",
            "48000", "-c:a", "pcm_s16le", "music.wav"], work)
    with wave.open(str(work / "music.wav"), "rb") as src, wave.open(str(work / "bed.wav"), "wb") as dst:
        dst.setparams(src.getparams())
        first, last = (point * 48 for point in plan.music_loop)
        last = min(last, src.getnframes())
        offset = music["offset_ms"] * 48
        require(offset < last, "Music offset exceeds decoded samples")
        seam = min(music["crossfade_ms"] * 48, (last - first) // 3)
        if needed <= last - offset:
            copy_frames(src, dst, offset, needed)
            return True
        # Only the small overlapping window is held in memory, even for long songs.
        if seam:
            ffmpeg(["-i", "music.wav", "-filter_complex",
                    f"[0:a]asplit[h][t];[h]atrim=start_sample={first}:end_sample={first+seam},asetpts=N/SR/TB[head];"
                    f"[t]atrim=start_sample={last-seam}:end_sample={last},asetpts=N/SR/TB[tail];"
                    f"[tail][head]acrossfade=ns={seam}:c1=tri:c2=tri",
                    "-f", "s16le", "seam.pcm"], work)
            overlap = (work / "seam.pcm").read_bytes()
            require(len(overlap) == seam * 4, "Music crossfade length mismatch")
        while needed:
            if needed <= last - offset:
                copy_frames(src, dst, offset, needed)
                break
            plain = last - seam - offset
            if plain > 0:
                copy_frames(src, dst, offset, plain)
                needed -= plain
                offset += plain
            if seam and needed:
                pos = offset - (last - seam)
                take = min(needed, seam - pos)
                dst.writeframesraw(overlap[4*pos:4*(pos+take)])
                needed -= take
            offset = first + seam
    return True


def duck_graph(plan):
    music = plan.music
    length = plan.body - plan.music_start
    effects = ["aformat=sample_fmts=fltp"]
    attack = min(music["fade_in_ms"], length)
    release = min(music["fade_out_ms"], length)
    if attack:
        effects.append("afade=t=in:d=" + seconds(attack))
    if release:
        effects.append(f"afade=t=out:st={seconds(length-release)}:d={seconds(release)}")
    effects += [f"adelay={plan.music_start}:all=1", "apad", f"atrim=end={seconds(plan.joined)}"]
    return ("[1:a]" + ",".join(effects) + "[bed];[bed][0:a:1]sidechaincompress="
            f"threshold={music['duck_threshold']}:ratio={music['duck_ratio']}:attack=20:release=250[duck]")


def moments(path):
    prefix = "lavfi.r128.M="
    result = {}
    for line in path.read_text().splitlines():
        if line.startswith("frame:"):
            timestamp = int(line.partition("pts:")[2].split()[0])
        elif line.startswith(prefix):
            result[timestamp] = float(line[len(prefix):])
    return result


def music_gain(plan, work):
    gain = plan.music["gain_db"]
    if not plan.music["auto_level"]:
        return gain
    graph = duck_graph(plan)
    for source, name in (("duck", "music"), ("0:a:2", "voice")):
        graph += (f";[{source}]asetpts=N/SR/TB,ebur128=metadata=1,ametadata=print:key=lavfi.r128.M:"
                  f"file={name}.log[{name}meter]")
    ffmpeg(["-f", "concat", "-safe", "1", "-i", "cuts.txt", "-i", "bed.wav",
            "-filter_complex", graph, "-map", "[musicmeter]", "-map", "[voicemeter]", "-f", "null", "-"], work)
    voice = moments(work / "voice.log")
    music = moments(work / "music.log")
    windows = [(v, music[t]) for t, v in voice.items() if v > -55 and music.get(t, -100) > -55]
    if not windows:
        return gain
    voice_energy = sum(10 ** (v/10) for v, _ in windows)
    music_energy = sum(10 ** (m/10) for _, m in windows)
    return gain + 10 * math.log10(voice_energy / music_energy) - 3
