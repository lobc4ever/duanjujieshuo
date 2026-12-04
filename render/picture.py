"""Per-cut picture and dry, ducking-key and isolated narration stems."""
from fractions import Fraction

from .media import aspect, ffmpeg, fit, seconds, stream
from .timeline import frame_at


def geometry(plan, cut):
    width, height = plan.size
    w, h = fit(aspect(plan.info[cut.asset]), plan.size)
    # Match yuv420p pad's chroma-aligned origin.
    left, top = (width - w) // 4 * 2, (height - h) // 4 * 2
    return w, h, left, top


def rectangles(plan, cut, geometry):
    w, h, left, top = geometry
    for box in cut.item.get("boxes", []):
        x, y, bw, bh = box["rect"]
        margin = bh * h * plan.expansion
        # Even pixel boundaries for crop and overlay on 4:2:0.
        x1 = max(left, left + 2 * int((x * w - margin) // 2))
        y1 = max(top, top + 2 * int((y * h - margin) // 2))
        x2 = min(left + w, left - 2 * int((-(x + bw) * w - margin) // 2))
        y2 = min(top + h, top - 2 * int((-(y + bh) * h - margin) // 2))
        yield box["start_ms"], box["end_ms"], x1, y1, x2 - x1, y2 - y1


def ass_time(ms):
    minutes, cs = divmod(max(0, round(ms / 10)), 6000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{cs // 100:02}.{cs % 100:02}"


def subtitles(plan, cut, boxes, path):
    w, h = plan.size
    size = max(8, round(min(w / 16, h / 14)))
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,{plan.font},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,{max(1,size/15):.2f},0,5,4,4,4,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    lines = [header]
    shift = cut.start - frame_at(cut.start, plan.fps) * 1000 / plan.fps
    for cue in cut.item["cues"]:
        a, b = cue["start_ms"], cue["end_ms"]
        points = sorted({a, b} | {t for box in boxes for t in box[:2] if a < t < b})
        # Literal text must never become an ASS override or a forced line break.
        literal = (cue["text"].replace("\\", "\\\u2060").replace("{", "\\{")
                   .replace("}", "\\}").replace("\n", "\\N"))
        for start, end in zip(points, points[1:]):
            active = [box for box in boxes if box[0] <= start < box[1]]
            x, y = w / 2, h * 0.86
            if active:
                x = (min(z[2] for z in active) + max(z[2]+z[4] for z in active)) / 2
                y = (min(z[3] for z in active) + max(z[3]+z[5] for z in active)) / 2
            x = max(size, min(w - size, x))
            y = max(size, min(h - size, y))
            lines.append(f"Dialogue: 0,{ass_time(start+shift)},{ass_time(end+shift)},Default,,0,0,0,,"
                         f"{{\\pos({x:.0f},{y:.0f})}}{literal}\n")
    path.write_text("".join(lines), encoding="utf-8")


def render_cut(plan, cut, index, work):
    width, height = plan.size
    w, h, left, top = dims = geometry(plan, cut)
    args = ["-ss", seconds(cut.source_in), "-t", seconds(cut.length), "-i", plan.paths[cut.asset]]
    info = plan.info[cut.asset]
    vid = stream(info, "video")["index"]
    graph = [f"[0:{vid}]fps={plan.fps}:start_time=0,scale={w}:{h},setsar=1,format=yuv420p,"
             f"pad={width}:{height}:{left}:{top},tpad=stop_mode=clone:stop_duration=0.2,"
             f"trim=end_frame={cut.frames},setpts=PTS-STARTPTS[v0]"]
    label = "v0"
    rate = 48000
    start_frame = frame_at(cut.start, plan.fps)
    # Adjacent cuts share sample boundaries even at rates such as 29 fps.
    samples = (round(Fraction((start_frame + cut.frames) * rate, plan.fps))
               - round(Fraction(start_frame * rate, plan.fps)))
    pcm = ("aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo,"
           f"apad,atrim=end_sample={samples},asetpts=N/SR/TB")
    original = stream(info, "audio")
    silent = f"anullsrc=r={rate}:cl=stereo,atrim=end_sample={samples}"
    if original and not (cut.mode == "outro" and cut.item.get("audio") == "mute"):
        graph.append(f"[0:{original['index']}]{pcm}[src]")
    else:
        graph.append(silent + "[src]")
    if cut.mode == "narration":
        boxes = list(rectangles(plan, cut, dims))
        shift = cut.start - start_frame * 1000 / plan.fps
        for i, (a, b, x, y, bw, bh) in enumerate(boxes, 1):
            graph.extend([f"[{label}]split[bg{i}][crop{i}]",
                          f"[crop{i}]crop={bw}:{bh}:{x}:{y},gblur=sigma={max(2,bh/4):.2f}[blur{i}]",
                          f"[bg{i}][blur{i}]overlay={x}:{y}:enable='gte(t,{seconds(a+shift)})"
                          f"*lt(t,{seconds(b+shift)})'[v{i}]"])
            label = f"v{i}"
        subs = work / f"c{index}.ass"
        subtitles(plan, cut, boxes, subs)
        graph.append(f"[{label}]ass={subs.name}[burn]")
        label = "burn"
        args += ["-i", plan.paths[cut.item["voice_asset_id"]]]
        graph.extend([f"[1:a:0]{pcm},volume={cut.item.get('voice_gain_db',0)}dB,asplit=3[vo][key][ref]",
                      f"[src]volume={cut.item.get('source_gain_db',-30)}dB[env]",
                      "[env][vo]amix=inputs=2:normalize=0[dry]"])
    else:
        graph += ["[src]asplit[dry][key]", silent + "[ref]"]
    name = f"cut{index}.nut"
    script = work / "cut.graph"
    script.write_text(";\n".join(graph), encoding="ascii")
    ffmpeg([*args, "-/filter_complex", script.name, "-map", f"[{label}]", "-map", "[dry]",
            "-map", "[key]", "-map", "[ref]", "-c:v", "libx264", "-preset", "ultrafast",
            "-crf", "0", "-threads:v", "4", "-bf", "0", "-c:a", "pcm_f32le", name], work)
    return name
