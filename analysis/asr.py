"""Chinese ASR with faster-whisper, silence/speech boundary chunking and overlap deduplication."""
from __future__ import annotations

import math
import os
import re
import threading
import wave
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import numpy as np


_HALLUCINATION_PHRASES = {
    "谢谢观看",
    "感谢观看",
    "请不吝点赞",
    "订阅频道",
    "字幕由",
    "优优独播剧场",
    "中文字幕",
    "谢谢大家",
    "thank you for watching",
    "thanks for watching",
}

_PUNCT_RE = re.compile(r"[\s，。！？、；：“”‘’\"'.,!?;:\-—…（）()《》【】\[\]]+")


def normalize_zh_text(text: str) -> str:
    return _PUNCT_RE.sub("", text or "").strip().lower()


def text_similarity(a: str, b: str) -> float:
    na, nb = normalize_zh_text(a), normalize_zh_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return min(len(na), len(nb)) / max(len(na), len(nb))
    return SequenceMatcher(None, na, nb).ratio()


def read_wav_16k(wav_path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    if not raw or rate <= 0:
        return np.zeros(0, dtype=np.float32), rate or 16000
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples, rate


def chunk_audio_by_silence(
    samples: np.ndarray,
    rate: int = 16000,
    *,
    max_chunk_ms: int = 30000,
    min_chunk_ms: int = 4000,
    overlap_ms: int = 1500,
    silence_rms: float = 0.008,
    min_silence_ms: int = 350,
    pad_ms: int = 200,
) -> tuple[list[tuple[int, int]], dict]:
    """Split 16 kHz audio along silence/speech boundaries with overlap on long continuous speech."""
    total_ms = round(len(samples) * 1000 / max(1, rate))
    if len(samples) == 0 or total_ms <= 0:
        return [], {"duration_ms": 0, "speech_ratio": 0.0, "audio_silent": True, "chunks": 0}

    frame_ms = 30
    step = max(1, round(rate * frame_ms / 1000))
    n_frames = len(samples) // step
    if n_frames == 0:
        rms = float(np.sqrt(np.mean(samples * samples)))
        silent = rms < silence_rms
        return ([] if silent else [(0, total_ms)]), {
            "duration_ms": total_ms,
            "speech_ratio": 0.0 if silent else 1.0,
            "audio_silent": silent,
            "chunks": 0 if silent else 1,
        }

    trimmed = samples[: n_frames * step].reshape(n_frames, step)
    frame_rms = np.sqrt(np.mean(trimmed * trimmed, axis=1))
    peak = float(np.max(np.abs(samples)))
    speech_mask = frame_rms >= silence_rms
    speech_ratio = float(np.mean(speech_mask))

    if peak < 0.015 or speech_ratio < 0.015:
        return [], {"duration_ms": total_ms, "speech_ratio": round(speech_ratio, 4), "audio_silent": True, "chunks": 0}

    # Find speech islands bridged across short pauses (< min_silence_ms).
    min_sil_frames = max(1, round(min_silence_ms / frame_ms))
    active = speech_mask.copy()
    gap_start: int | None = None
    for i in range(n_frames):
        if not active[i]:
            if gap_start is None:
                gap_start = i
        else:
            if gap_start is not None and (i - gap_start) < min_sil_frames:
                active[gap_start:i] = True
            gap_start = None

    spans: list[tuple[int, int]] = []
    in_span = False
    span_start = 0
    for i in range(n_frames):
        if active[i] and not in_span:
            in_span = True
            span_start = i
        elif not active[i] and in_span:
            in_span = False
            s_ms = max(0, span_start * frame_ms - pad_ms)
            e_ms = min(total_ms, i * frame_ms + pad_ms)
            if e_ms > s_ms:
                spans.append((s_ms, e_ms))
    if in_span:
        s_ms = max(0, span_start * frame_ms - pad_ms)
        spans.append((s_ms, total_ms))

    # Merge adjacent spans up to max_chunk_ms; split overly long spans with overlap_ms.
    chunks: list[tuple[int, int]] = []
    for s_ms, e_ms in spans:
        if chunks and (e_ms - chunks[-1][0]) <= max_chunk_ms and (s_ms - chunks[-1][1]) <= max(min_silence_ms * 4, min_chunk_ms // 2):
            chunks[-1] = (chunks[-1][0], e_ms)
        else:
            chunks.append((s_ms, e_ms))

    final_chunks: list[tuple[int, int]] = []
    for s_ms, e_ms in chunks:
        if e_ms - s_ms <= max_chunk_ms:
            final_chunks.append((s_ms, e_ms))
            continue
        cursor = s_ms
        while cursor < e_ms:
            end = min(e_ms, cursor + max_chunk_ms)
            if end < e_ms:
                # Prefer cutting near the lowest-energy frame in the final 20% of the chunk.
                search_start = max(cursor + min_chunk_ms, end - max(2000, overlap_ms * 2))
                f_lo = min(n_frames - 1, search_start // frame_ms)
                f_hi = min(n_frames, end // frame_ms)
                if f_hi > f_lo:
                    valley = f_lo + int(np.argmin(frame_rms[f_lo:f_hi]))
                    if frame_rms[valley] < silence_rms * 1.5:
                        end = min(e_ms, valley * frame_ms + pad_ms)
            final_chunks.append((cursor, end))
            if end >= e_ms:
                break
            next_cursor = max(cursor + min_chunk_ms, end - overlap_ms)
            if next_cursor <= cursor:
                break
            cursor = next_cursor

    return final_chunks, {
        "duration_ms": total_ms,
        "speech_ratio": round(speech_ratio, 4),
        "audio_silent": False,
        "chunks": len(final_chunks),
    }


def deduplicate_overlap_segments(segments: list[dict], *, overlap_tolerance_ms: int = 500) -> list[dict]:
    """Deduplicate overlapping utterances produced across adjacent chunk overlaps."""
    if not segments:
        return []
    ordered = sorted(segments, key=lambda s: (s["source_in_ms"], s["source_out_ms"]))
    kept: list[dict] = []
    for seg in ordered:
        text = (seg.get("text") or "").strip()
        if not normalize_zh_text(text):
            continue
        if not kept:
            kept.append(dict(seg))
            continue
        prev = kept[-1]
        ov_start = max(prev["source_in_ms"], seg["source_in_ms"])
        ov_end = min(prev["source_out_ms"], seg["source_out_ms"])
        overlap = ov_end - ov_start
        near_overlap = overlap > -overlap_tolerance_ms
        if near_overlap:
            sim = text_similarity(prev["text"], text)
            min_len = max(1, min(prev["source_out_ms"] - prev["source_in_ms"], seg["source_out_ms"] - seg["source_in_ms"]))
            time_ratio = max(0.0, overlap) / min_len
            if sim >= 0.72 or (time_ratio >= 0.5 and sim >= 0.45):
                # Prefer the more complete / higher-confidence transcription.
                prev_score = float(prev.get("confidence", 0.5)) + 0.004 * len(normalize_zh_text(prev["text"]))
                cur_score = float(seg.get("confidence", 0.5)) + 0.004 * len(normalize_zh_text(text))
                if cur_score > prev_score:
                    kept[-1] = dict(seg)
                continue
            if overlap > 0:
                # Trim minor boundary overlap so utterances remain strictly ordered.
                mid = (ov_start + ov_end) // 2
                if prev["source_in_ms"] < mid < seg["source_out_ms"]:
                    prev["source_out_ms"] = mid
                    seg = dict(seg, source_in_ms=mid)
        kept.append(dict(seg))
    return kept


def _is_hallucination(text: str, no_speech_prob: float) -> bool:
    norm = normalize_zh_text(text)
    if not norm:
        return True
    if no_speech_prob >= 0.75:
        return True
    if norm in _HALLUCINATION_PHRASES and no_speech_prob >= 0.3:
        return True
    if len(norm) >= 6 and len(set(norm)) == 1:
        return True
    return False


class FasterWhisperEngine:
    """Thread-safe lazy local faster-whisper engine running on CPU INT8 by default."""

    _lock = threading.Lock()
    _cache: dict[tuple[str, str, str, int], Any] = {}

    def __init__(
        self,
        model_name: str | None = None,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int | None = None,
        beam_size: int = 3,
        initial_prompt: str = "以下是简体中文短剧对白，包含人物姓名和日常口语。",
    ):
        self.model_name = model_name or os.environ.get("DUANJU_ASR_MODEL", "small")
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads or min(8, os.cpu_count() or 4)
        self.beam_size = beam_size
        self.initial_prompt = initial_prompt
        self._version = "unknown"

    def _load(self):
        import faster_whisper  # type: ignore

        self._version = getattr(faster_whisper, "__version__", "unknown")
        key = (self.model_name, self.device, self.compute_type, self.cpu_threads)
        with self._lock:
            model = self._cache.get(key)
            if model is None:
                model = faster_whisper.WhisperModel(
                    self.model_name,
                    device=self.device,
                    compute_type=self.compute_type,
                    cpu_threads=self.cpu_threads,
                )
                self._cache[key] = model
            return model

    def info(self) -> dict:
        return {
            "engine": "faster-whisper",
            "version": self._version,
            "model": self.model_name,
            "device": self.device,
            "compute_type": self.compute_type,
            "cpu_threads": self.cpu_threads,
            "beam_size": self.beam_size,
            "language": "zh",
        }

    def transcribe_chunk(self, audio_f32: np.ndarray, chunk_start_ms: int) -> list[dict]:
        model = self._load()
        segs, _ = model.transcribe(
            audio_f32,
            language="zh",
            beam_size=self.beam_size,
            initial_prompt=self.initial_prompt,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=True,
        )
        out: list[dict] = []
        for s in segs:
            text = (s.text or "").strip()
            no_speech = float(getattr(s, "no_speech_prob", 0.0) or 0.0)
            if _is_hallucination(text, no_speech):
                continue
            avg_logprob = float(getattr(s, "avg_logprob", -0.4) or -0.4)
            conf = max(0.05, min(0.99, math.exp(max(-4.0, avg_logprob)) * (1.0 - 0.5 * no_speech)))
            in_ms = chunk_start_ms + max(0, round(float(s.start) * 1000))
            out_ms = chunk_start_ms + max(0, round(float(s.end) * 1000))
            if out_ms <= in_ms:
                out_ms = in_ms + 100
            out.append(
                {
                    "source_in_ms": int(in_ms),
                    "source_out_ms": int(out_ms),
                    "text": text,
                    "confidence": round(float(conf), 4),
                    "no_speech_prob": round(no_speech, 4),
                }
            )
        return out


def _overlap_shots(shots: list[dict], in_ms: int, out_ms: int) -> list[str]:
    return [s["shot_id"] for s in shots if s["source_in_ms"] < out_ms and s["source_out_ms"] > in_ms]


def run_asr(
    audio_path: Path | None,
    *,
    asset_id: str,
    episode: int,
    source_duration_ms: int,
    audio_offset_ms: int = 0,
    shots: list[dict] | None = None,
    engine: Any | None = None,
    max_chunk_ms: int = 30000,
    overlap_ms: int = 1500,
    check_fn: Callable[[], None] | None = None,
) -> dict:
    """Run silence-chunked Chinese ASR on 16 kHz mono WAV and map to source_rel_ms."""
    if engine is None:
        engine = FasterWhisperEngine()
    if audio_path is None or not audio_path.is_file():
        return {
            "segments": [],
            "audio_silent": True,
            "chunk_stats": {"duration_ms": 0, "speech_ratio": 0.0, "audio_silent": True, "chunks": 0},
            "engine_info": engine.info() if hasattr(engine, "info") else {"engine": "custom"},
        }

    samples, rate = read_wav_16k(audio_path)
    chunks, stats = chunk_audio_by_silence(samples, rate, max_chunk_ms=max_chunk_ms, overlap_ms=overlap_ms)
    if stats["audio_silent"] or not chunks:
        return {
            "segments": [],
            "audio_silent": True,
            "chunk_stats": stats,
            "engine_info": engine.info() if hasattr(engine, "info") else {"engine": "custom"},
        }

    raw_segments: list[dict] = []
    for c_start_ms, c_end_ms in chunks:
        if check_fn:
            check_fn()
        i0 = max(0, round(c_start_ms * rate / 1000))
        i1 = min(len(samples), round(c_end_ms * rate / 1000))
        if i1 <= i0:
            continue
        chunk_segs = engine.transcribe_chunk(samples[i0:i1], c_start_ms)
        for seg in chunk_segs:
            s_in = max(0, min(source_duration_ms - 1, seg["source_in_ms"] + audio_offset_ms))
            s_out = max(s_in + 1, min(source_duration_ms, seg["source_out_ms"] + audio_offset_ms))
            raw_segments.append(
                {
                    **seg,
                    "source_in_ms": int(s_in),
                    "source_out_ms": int(s_out),
                }
            )

    deduped = deduplicate_overlap_segments(raw_segments)
    shot_list = shots or []
    final_segments: list[dict] = []
    for idx, seg in enumerate(deduped, 1):
        final_segments.append(
            {
                "asr_id": f"ep{episode:02d}-asr{idx:04d}",
                "asset_id": asset_id,
                "episode": episode,
                "source_in_ms": int(seg["source_in_ms"]),
                "source_out_ms": int(seg["source_out_ms"]),
                "text": seg["text"],
                "confidence": float(seg.get("confidence", 0.5)),
                "no_speech_prob": float(seg.get("no_speech_prob", 0.0)),
                "shot_ids": _overlap_shots(shot_list, seg["source_in_ms"], seg["source_out_ms"]),
            }
        )

    return {
        "segments": final_segments,
        "audio_silent": False,
        "chunk_stats": stats,
        "engine_info": engine.info() if hasattr(engine, "info") else {"engine": "custom"},
    }
