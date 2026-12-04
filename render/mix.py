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
        length = src.getnframes()
        offset = music["offset_ms"] * 48
        require(offset < length, "Music offset exceeds decoded samples")
        seam = min(music["crossfade_ms"] * 48, length // 3)
        # Only the small overlapping window is held in memory, even for long songs.
        if seam:
            ffmpeg(["-i", "music.wav", "-filter_complex",
                    f"[0:a]asplit[h][t];[h]atrim=end_sample={seam},asetpts=N/SR/TB[head];"
                    f"[t]atrim=start_sample={length-seam},asetpts=N/SR/TB[tail];"
                    f"[tail][head]acrossfade=ns={seam}:c1=tri:c2=tri",
                    "-f", "s16le", "seam.pcm"], work)
            overlap = (work / "seam.pcm").read_bytes()
            require(len(overlap) == seam * 4, "Music crossfade length mismatch")
        while needed:
            plain = min(needed, max(0, length - seam - offset))
            if plain:
                copy_frames(src, dst, offset, plain)
                needed -= plain
                offset += plain
            if seam and needed:
                pos = offset - (length - seam)
                take = min(needed, seam - pos)
                dst.writeframesraw(overlap[4*pos:4*(pos+take)])
                needed -= take
            offset = seam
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
    return [float(line[len(prefix):]) for line in path.read_text().splitlines() if line.startswith(prefix)]


def music_gain(plan, work):
    gain = plan.music["gain_db"]
    if not plan.music["auto_level"]:
        return gain
    graph = duck_graph(plan)
    for source, name in (("duck", "music"), ("0:a:2", "voice")):
        graph += (f";[{source}]ebur128=metadata=1,ametadata=print:key=lavfi.r128.M:"
                  f"file={name}.log[{name}meter]")
    ffmpeg(["-f", "concat", "-safe", "1", "-i", "cuts.txt", "-i", "bed.wav",
            "-filter_complex", graph, "-map", "[musicmeter]", "-map", "[voicemeter]", "-f", "null", "-"], work)
    windows = [(v, m) for v, m in zip(moments(work / "voice.log"), moments(work / "music.log"))
               if v > -55 and m > -55]
    if not windows:
        return gain
    voice = sum(10 ** (v/10) for v, _ in windows)
    bgm = sum(10 ** (m/10) for _, m in windows)
    return gain + 10 * math.log10(voice / bgm) - 3
