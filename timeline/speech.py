"""Local Chinese TTS. Sentence cues use PCM sample counts, never character estimates."""
import json
import math
import os
import re
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from api.store import Problem, digest, encode
from worker.media import sha

SAMPLE_RATE = 24000


def sentences(text):
    # Keep punctuation and closing quotes attached; newline is also a sentence boundary.
    return [s.strip() for s in re.findall(r'[^。！？!?\n]+[。！？!?]*[”’」』"]*|[。！？!?]+', text) if s.strip()]


class WindowsSpeech:
    def __init__(self, root, voice="", rate=0):
        self.root, self.voice, self.rate = Path(root), voice, rate
        if os.name != "nt":
            raise Problem(422, "TTS_ENGINE_UNAVAILABLE", next_action="在 Windows 安装 zh-CN 桌面语音。")
        self.info = {**self._run([]), "adapter_version": 1, "rate": rate, "sample_rate": SAMPLE_RATE}

    def _run(self, items):
        self.root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="tts-", dir=self.root) as tmp:
            request = Path(tmp) / "request.json"
            request.write_text(encode(dict(voice=self.voice, rate=self.rate, items=items)), encoding="utf-8")
            shell = Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            try:
                res = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-File",
                                      str(Path(__file__).with_name("speak.ps1")), "-RequestFile", str(request)],
                                     capture_output=True, timeout=180, creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise Problem(422, "TTS_ENGINE_UNAVAILABLE", message=str(exc)) from exc
            if res.returncode:
                raise Problem(422, "TTS_ENGINE_UNAVAILABLE", message=res.stderr.decode("utf-8", "replace")[-1200:])
            return json.loads(res.stdout.decode("utf-8-sig"))

    def synthesize(self, text, path):
        self._run([dict(text=text, path=str(path))])


def wave_data(path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (24000, 1, 2, "NONE"):
            raise Problem(422, "INVALID_TTS_PCM")
        count = wav.getnframes()
        if count <= 0:
            raise Problem(422, "EMPTY_TTS_AUDIO")
        return count, wav.readframes(count)


def write_wave(path, pcm):
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)


def segment_voice(ctx, segment, engine, source_hash):
    lines = sentences(segment["text"])
    if not lines:
        raise Problem(422, "EMPTY_NARRATION", segment_id=segment["segment_id"])
    key = digest(dict(text=segment["text"], engine=engine.info, source=source_hash,
                      evidence=segment.get("evidence_ids", []), version=1))
    folder = ctx.root / "segments" / key
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / "voice.json"
    output = folder / "voice.wav"
    if manifest_path.is_file() and output.is_file():
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if cached.get("key") == key and cached.get("sha256") == sha(output):
                wave_data(output)
                return {**cached, "path": output, "reused": True}
        except (ValueError, KeyError, wave.Error):
            pass
    # Sentence-level cache survives edits to another sentence of the same segment.
    cache = ctx.root / "segments" / "sentences"
    cache.mkdir(parents=True, exist_ok=True)
    total, chunks, cues, generated = 0, [], [], 0
    for text in lines:
        ctx.check()
        sentence_key = digest(dict(text=text, engine=engine.info))
        wav_path, checksum_path = cache / (sentence_key + ".wav"), cache / (sentence_key + ".sha256")
        valid = wav_path.is_file() and checksum_path.is_file() and sha(wav_path) == checksum_path.read_text()
        if not valid:
            tmp = cache / (sentence_key + "." + ctx.owner + ".wav")
            try:
                engine.synthesize(text, tmp)
                wave_data(tmp)
                ctx.check()
                os.replace(tmp, wav_path)
                checksum_path.write_text(sha(wav_path), encoding="ascii")
            finally:
                tmp.unlink(missing_ok=True)
            generated += 1
        count, pcm = wave_data(wav_path)
        cues.append(dict(start_ms=round(total * 1000 / SAMPLE_RATE),
                         end_ms=math.ceil((total + count) * 1000 / SAMPLE_RATE), text=text))
        total += count
        chunks.append(pcm)
    # Adjacent cue rounding uses the same sample boundary.
    for first, following in zip(cues, cues[1:]):
        first["end_ms"] = following["start_ms"]
    tmp = folder / (ctx.owner + ".wav")
    write_wave(tmp, b"".join(chunks))
    ctx.check()
    os.replace(tmp, output)
    result = dict(key=key, sha256=sha(output), duration_ms=math.ceil(total * 1000 / SAMPLE_RATE),
                  samples=total, cues=cues, engine=engine.info, generated_sentences=generated)
    tmp_manifest = folder / (ctx.owner + ".json")
    tmp_manifest.write_text(encode(result), encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)
    return {**result, "path": output, "reused": False}
