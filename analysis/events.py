"""Cross-modal evidence fusion (ASR + OCR + Caller Vision), conflict detection, event indexing and highlight ranking."""
from __future__ import annotations

import re
from collections import Counter

from .asr import normalize_zh_text, text_similarity

# Common Chinese surnames (top 100+ drama surnames) for lightweight name extraction.
_SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐"
    "费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄"
    "和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁"
    "杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍"
    "虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚"
    "陆程傅裴温宁庄白叶秦苏慕容欧阳司徒上官"
)

_STOP_NAME_WORDS = {
    "什么", "怎么", "为什么", "不是", "没有", "已经", "现在", "知道", "觉得", "可能",
    "应该", "可以", "真的", "突然", "原来", "其实", "但是", "所以", "因为", "如果",
    "还是", "不过", "只是", "这个", "那个", "这里", "那里", "今天", "明天", "昨天",
    "时候", "地方", "事情", "东西", "问题", "办法", "意思", "关系", "朋友", "家人",
    "先生", "小姐", "夫人", "总裁", "少爷", "老板", "医生", "警察", "律师", "老师",
    "爸爸", "妈妈", "哥哥", "姐姐", "弟弟", "妹妹", "老公", "老婆", "孩子", "女人",
    "男人", "女子", "男子", "女孩", "男孩", "大家", "别人", "自己", "我们", "你们",
    "他们", "她们", "一样", "一直", "一起", "一切", "一点", "一下", "不要", "不能",
    "不会", "不敢", "不想", "必须", "一定", "马上", "立刻", "赶紧", "千万", "到底",
    "竟然", "居然", "果然", "难道", "终于", "开始", "结束", "回来", "出去", "进去",
    "过去", "过来", "起来", "下去", "出来", "进来", "看到", "看见", "听到", "听见",
    "找到", "发现", "打开", "推开", "拿出", "递给", "接过", "转身", "后退", "离开",
    "看着", "盯着", "拿着", "举起", "放下", "站在", "坐在", "走进", "走出", "跑向",
    "刚才", "以后", "以前", "之前", "之后", "里面", "外面", "上面", "下面", "旁边",
    "面前", "背后", "手里", "眼中", "脸上", "心里", "门口", "房间", "走廊", "客厅",
    "信封", "信纸", "落款", "印章", "文件", "钥匙", "手机", "照片", "监控", "录音",
    "证据", "秘密", "真相", "谎言", "计划", "交易", "合同", "离婚", "结婚", "婚礼",
}

_NON_NAME_CHAR = set(
    "的了是在有和就不人都一上也很到说要去你会着没有看这那他她它我你把被给从向对让叫却又还再刚已正才并只就都"
    "吗呢吧啊呀哦嗯哼唉哎嘛啦哇个些件张封把条只位名种次遍回下中大小多高长新旧好坏真假快慢冷热前后左右上下里外"
    "进出开关闭拿放举推拉打抢扔跑走站坐躺笑哭怒惊怕问答案信纸印门手眼脸头心声话字句事人钱车房路夜天日年时分秒"
    "色火漆红白黑蓝绿黄青紫灰棕金银铜铁木石水土风雷光影窗桌椅灯墙地角边圆方线框字剧画镜片集段声词曲"
)

_CONFLICT_CUES = (
    "背叛", "揭穿", "发现", "谎言", "秘密", "真相", "离婚", "威胁", "质问", "争吵", "耳光",
    "推开", "抢", "夺", "打", "撞", "逃", "追", "后退", "震惊", "愤怒", "崩溃", "哭", "跪",
    "杀", "毒", "陷阱", "栽赃", "伪造", "证据", "录音", "监控", "印章", "遗嘱", "破产", "复仇",
    "回来", "身份", "曝光", "反击", "对峙", "摔", "撕", "烧", "藏", "偷", "闯入",
)

_QUESTION_CUES = (
    "?", "？", "到底", "究竟", "谁", "为什么", "怎么会", "难道", "真相", "秘密", "去哪", "是谁", "怎么可能", "落款",
)

_CAUSE_CUES = ("因为", "由于", "为了", "既然", "原来", "其实", "得知", "看到", "发现", "听到")
_EFFECT_CUES = ("所以", "于是", "结果", "随即", "立刻", "突然", "决定", "转身", "后退", "离开", "崩溃")


def extract_zh_names(texts: list[str], explicit_names: list[str] | None = None) -> list[str]:
    """Extract likely Chinese personal names from OCR/ASR/vision texts without heavy external NER."""
    found: Counter[str] = Counter()
    for name in explicit_names or []:
        clean = (name or "").strip()
        if 2 <= len(clean) <= 4:
            found[clean] += 5

    # Match 3-char (Surname + 2 chars) Chinese names with clear boundaries.
    for text in texts:
        if not text:
            continue
        # Remove punctuation into segments so names never cross clause boundaries.
        for chunk in re.split(r"[^\u4e00-\u9fff]+", text):
            n = len(chunk)
            if n < 2:
                continue
            i = 0
            while i < n:
                ch = chunk[i]
                if ch in _SURNAMES and i + 3 <= n:
                    cand3 = chunk[i : i + 3]
                    if (
                        cand3 not in _STOP_NAME_WORDS
                        and cand3[:2] not in _STOP_NAME_WORDS
                        and cand3[1:] not in _STOP_NAME_WORDS
                        and cand3[1] not in _NON_NAME_CHAR
                        and cand3[2] not in _NON_NAME_CHAR
                    ):
                        # Prefer 3-char name when preceded by boundary/verb or followed by verb/boundary.
                        prev_ok = i == 0 or chunk[i - 1] in _NON_NAME_CHAR or chunk[i - 1] in "对给跟和与被让叫找问替向说喊"
                        next_ok = (i + 3 == n) or chunk[i + 3] in _NON_NAME_CHAR or chunk[i + 3] in "把将却突然说问看听拿递推走来去是"
                        if prev_ok or next_ok:
                            found[cand3] += 2
                            i += 3
                            continue
                i += 1

    # Return names ordered by frequency, capping obvious noise.
    ordered = [name for name, cnt in found.most_common(12) if cnt >= 2]
    return ordered


def _overlaps(a_in: int, a_out: int, b_in: int, b_out: int) -> int:
    return max(0, min(a_out, b_out) - max(a_in, b_in))


def _asset_playback(project_id: str, asset_id: str, in_ms: int, out_ms: int, thumb_frame: dict | None) -> dict:
    return {
        "asset_id": asset_id,
        "artifact_url": f"/projects/{project_id}/artifacts/{asset_id}",
        "source_in_ms": int(in_ms),
        "source_out_ms": int(out_ms),
        "start_sec": round(in_ms / 1000.0, 3),
        "end_sec": round(out_ms / 1000.0, 3),
        "thumbnail_frame_id": thumb_frame["frame_id"] if thumb_frame else None,
        "thumbnail_url": f"/projects/{project_id}/analysis/frames/{thumb_frame['frame_id']}" if thumb_frame else None,
    }


def segment_boxes_for_interval(
    subtitle_tracks: list[dict],
    asset_id: str,
    source_in_ms: int,
    source_out_ms: int,
) -> list[dict]:
    """Convert episode subtitle tracks into render-ready segment-relative boxes[] for [source_in_ms, source_out_ms)."""
    boxes: list[dict] = []
    for tr in subtitle_tracks:
        if tr.get("cleared"):
            continue
        if tr["asset_id"] != asset_id:
            continue
        ov_in = max(source_in_ms, int(tr["start_ms"]))
        ov_out = min(source_out_ms, int(tr["end_ms"]))
        if ov_out <= ov_in:
            continue
        boxes.append(
            {
                "start_ms": int(ov_in - source_in_ms),
                "end_ms": int(ov_out - source_in_ms),
                "rect": [float(v) for v in tr["rect"]],
                "track_id": tr["track_id"],
                "line_index": int(tr.get("line_index", 0)),
            }
        )
    boxes.sort(key=lambda b: (b["start_ms"], b["line_index"], b["rect"][1]))
    return boxes


def build_evidence_and_events(
    project_id: str,
    assets: dict[str, dict],
    shots: list[dict],
    frames: list[dict],
    asr_segments: list[dict],
    subtitle_tracks: list[dict],
    observations: list[dict],
) -> dict:
    """Fuse ASR, OCR and Caller Vision into traceable evidence items, episode events and ranked highlights."""
    frames_by_id = {f["frame_id"]: f for f in frames}
    frames_by_shot: dict[str, list[dict]] = {}
    for f in frames:
        frames_by_shot.setdefault(f["shot_id"], []).append(f)
    for flist in frames_by_shot.values():
        flist.sort(key=lambda x: x["source_ms"])

    obs_by_shot = {o["shot_id"]: o for o in observations}

    # 1. Unified evidence ledger.
    evidence_items: list[dict] = []
    for seg in asr_segments:
        evidence_items.append(
            {
                "evidence_id": seg["asr_id"],
                "kind": "asr",
                "source": "local_asr",
                "asset_id": seg["asset_id"],
                "episode": int(seg["episode"]),
                "shot_ids": list(seg.get("shot_ids", [])),
                "source_in_ms": int(seg["source_in_ms"]),
                "source_out_ms": int(seg["source_out_ms"]),
                "text": seg["text"],
                "confidence": float(seg["confidence"]),
            }
        )

    active_tracks = [t for t in subtitle_tracks if not t.get("cleared")]
    for tr in active_tracks:
        evidence_items.append(
            {
                "evidence_id": tr["track_id"],
                "kind": "ocr_subtitle",
                "source": "local_ocr",
                "asset_id": tr["asset_id"],
                "episode": int(tr["episode"]),
                "shot_ids": [tr["shot_id"]],
                "source_in_ms": int(tr["start_ms"]),
                "source_out_ms": int(tr["end_ms"]),
                "text": tr["text"],
                "rect": tr["rect"],
                "line_index": int(tr.get("line_index", 0)),
                "line_count": int(tr.get("line_count", 1)),
                "confidence": float(tr["confidence"]),
                "low_confidence": bool(tr.get("low_confidence", False)),
            }
        )

    for obs in observations:
        evidence_items.append(
            {
                "evidence_id": f"vis-{obs['shot_id']}",
                "kind": "vision",
                "source": obs.get("source", "caller_agent"),
                "asset_id": obs["asset_id"],
                "episode": int(obs["episode"]),
                "shot_ids": [obs["shot_id"]],
                "batch_id": obs["batch_id"],
                "source_in_ms": int(obs["source_in_ms"]),
                "source_out_ms": int(obs["source_out_ms"]),
                "status": obs["status"],
                "text": obs["observation"] if obs["status"] == "observed" else (obs.get("reason") or obs["observation"]),
                "reason": obs.get("reason"),
                "frame_ids": list(obs["frame_ids"]),
                "frame_timestamps_ms": list(obs["frame_timestamps_ms"]),
                "confidence": 0.92 if obs["status"] == "observed" else 0.35,
            }
        )

    # 2. Build episode-level events anchored on shots (preserving source timecodes and provenance).
    shots_ordered = sorted(shots, key=lambda s: (int(s["episode"]), int(s["shot_index"])))
    events: list[dict] = []
    ep_counters: dict[int, int] = {}
    prev_event_by_ep: dict[int, str] = {}
    seen_action_texts: list[str] = []

    for shot in shots_ordered:
        sid = shot["shot_id"]
        aid = shot["asset_id"]
        ep = int(shot["episode"])
        s_in, s_out = int(shot["source_in_ms"]), int(shot["source_out_ms"])

        s_asr = [a for a in asr_segments if a["asset_id"] == aid and _overlaps(s_in, s_out, a["source_in_ms"], a["source_out_ms"]) > 0]
        s_ocr = [t for t in active_tracks if t["shot_id"] == sid or (t["asset_id"] == aid and _overlaps(s_in, s_out, t["start_ms"], t["end_ms"]) > 0)]
        s_obs = obs_by_shot.get(sid)
        s_frames = frames_by_shot.get(sid, [])

        # Skip completely empty filler shots only if they have zero ASR, zero OCR, zero Vision AND very low motion.
        # Keep every shot that has ANY evidence OR significant visual motion so silent action shots always surface!
        has_any_signal = bool(s_asr or s_ocr or s_obs or float(shot.get("motion_peak", 0)) >= 5.0 or len(shots_ordered) <= 8)
        if not has_any_signal:
            continue

        # Merge OCR lines by start_ms + line_index into chronological subtitle text.
        s_ocr_sorted = sorted(s_ocr, key=lambda t: (t["start_ms"], t.get("line_index", 0), t["rect"][1]))
        ocr_text = " ".join(t["text"] for t in s_ocr_sorted).strip()
        asr_text = " ".join(a["text"] for a in sorted(s_asr, key=lambda x: x["source_in_ms"])).strip()

        # Cross-modal conflict detection (证据矛盾处标记待核对).
        conflicts: list[dict] = []
        needs_review = False
        if asr_text and ocr_text:
            sim = text_similarity(asr_text, ocr_text)
            if sim < 0.35:
                needs_review = True
                conflicts.append(
                    {
                        "type": "ASR_OCR_MISMATCH",
                        "similarity": round(sim, 3),
                        "asr_text": asr_text,
                        "ocr_text": ocr_text,
                        "evidence_ids": [a["asr_id"] for a in s_asr] + [t["track_id"] for t in s_ocr_sorted],
                        "message": "语音转写与画面字幕差异较大，请回看原片核对。",
                    }
                )
        if s_obs and s_obs["status"] == "uncertain":
            needs_review = True
            conflicts.append(
                {
                    "type": "VISION_UNCERTAIN",
                    "evidence_ids": [f"vis-{sid}"],
                    "message": s_obs.get("reason") or "调用方智能体标记该镜头视觉信息不确定，需人工复核。",
                }
            )
        if any(t.get("low_confidence") for t in s_ocr_sorted):
            needs_review = True
            conflicts.append(
                {
                    "type": "LOW_CONFIDENCE_OCR",
                    "evidence_ids": [t["track_id"] for t in s_ocr_sorted if t.get("low_confidence")],
                    "message": "字幕识别置信度偏低，可在工作台核对或修正字幕框。",
                }
            )

        # Prefer OCR text for exact Chinese name orthography when ASR and OCR corroborate; else keep both.
        corroborated = bool(ocr_text and asr_text and text_similarity(asr_text, ocr_text) >= 0.45)
        if ocr_text and asr_text:
            dialogue = ocr_text if corroborated else f"{ocr_text}（语音：{asr_text}）"
        else:
            dialogue = ocr_text or asr_text

        visual_obs_text = ""
        obs_meta = (s_obs or {}).get("meta") or {}
        if s_obs:
            visual_obs_text = s_obs["observation"] if s_obs["status"] == "observed" else f"[待核对] {s_obs.get('reason') or s_obs['observation']}"

        explicit_chars = list(obs_meta.get("characters", [])) if isinstance(obs_meta, dict) else []
        name_sources = [ocr_text, visual_obs_text] if corroborated else [ocr_text, visual_obs_text, asr_text]
        characters = extract_zh_names(name_sources, explicit_names=explicit_chars)

        action_parts = []
        if visual_obs_text:
            action_parts.append(visual_obs_text)
        if dialogue:
            action_parts.append(f"对白：{dialogue}")
        if not action_parts:
            action_parts.append(f"第{ep}集镜头 {sid} 画面动作变化（待视觉观察补充）")
        action = "；".join(action_parts)

        # Extract cause / effect / unresolved question hints from vision metadata or Chinese cues.
        combined_text = f"{visual_obs_text} {dialogue}".strip()
        cause = (obs_meta.get("cause") if isinstance(obs_meta, dict) else None) or (
            combined_text if any(c in combined_text for c in _CAUSE_CUES) else None
        )
        effect = (obs_meta.get("effect") if isinstance(obs_meta, dict) else None) or (
            combined_text if any(c in combined_text for c in _EFFECT_CUES) else None
        )
        unresolved = (obs_meta.get("unresolved_question") if isinstance(obs_meta, dict) else None) or (
            dialogue if any(q in combined_text for q in _QUESTION_CUES) else None
        )

        # Cited frames: prefer caller-cited frame_ids, else fall back to shot's extracted keyframes.
        if s_obs and s_obs.get("frame_ids"):
            cited_frame_ids = list(s_obs["frame_ids"])
        else:
            cited_frame_ids = [f["frame_id"] for f in s_frames]
        cited_frames = [
            {
                "frame_id": fid,
                "source_ms": int(frames_by_id[fid]["source_ms"]),
                "source_pts": int(frames_by_id[fid]["source_pts"]),
                "url": f"/projects/{project_id}/analysis/frames/{fid}",
            }
            for fid in cited_frame_ids
            if fid in frames_by_id
        ]
        thumb = frames_by_id.get(cited_frame_ids[0]) if cited_frame_ids and cited_frame_ids[0] in frames_by_id else (s_frames[0] if s_frames else None)

        ev_ids = (
            [a["asr_id"] for a in s_asr]
            + [t["track_id"] for t in s_ocr_sorted]
            + ([f"vis-{sid}"] if s_obs else [])
        )

        # Compute confidence across available evidence streams.
        confs = [float(a["confidence"]) for a in s_asr] + [float(t["confidence"]) for t in s_ocr_sorted]
        if s_obs:
            confs.append(0.92 if s_obs["status"] == "observed" else 0.35)
        confidence = round(sum(confs) / len(confs), 4) if confs else 0.5

        # Scoring: mainline_relevance, conflict, information_gain, redundancy_penalty.
        conflict_hits = sum(1 for kw in _CONFLICT_CUES if kw in combined_text)
        question_hit = 1.0 if unresolved else 0.0
        motion_norm = min(1.0, float(shot.get("motion_peak", 0.0)) / 30.0)
        has_observed_vision = bool(s_obs and s_obs["status"] == "observed")

        mainline_rel = min(
            1.0,
            0.25
            + (0.25 if characters else 0.0)
            + (0.25 if has_observed_vision else 0.0)
            + (0.15 if dialogue else 0.0)
            + (0.10 if ep == 1 and int(shot["shot_index"]) == 1 else 0.0),
        )
        conflict_score = min(
            1.0,
            0.15 * conflict_hits
            + (0.35 if (isinstance(obs_meta, dict) and obs_meta.get("conflict")) else 0.0)
            + 0.25 * question_hit
            + (0.25 * motion_norm if has_observed_vision else 0.1 * motion_norm),
        )
        info_gain = min(
            1.0,
            (0.40 if has_observed_vision else 0.0)
            + (0.30 if dialogue else 0.0)
            + (0.20 if characters else 0.0)
            + (0.15 if (isinstance(obs_meta, dict) and obs_meta.get("scene_change")) else 0.0)
            + 0.10 * motion_norm,
        )
        redundancy = max((text_similarity(combined_text, prev) for prev in seen_action_texts), default=0.0) if combined_text else 0.0
        if combined_text:
            seen_action_texts.append(combined_text)

        total_score = round(
            max(0.0, 0.35 * mainline_rel + 0.30 * conflict_score + 0.35 * info_gain - 0.25 * redundancy),
            4,
        )

        ep_counters[ep] = ep_counters.get(ep, 0) + 1
        event_id = f"ev-ep{ep:02d}-{ep_counters[ep]:03d}"
        prereq = [prev_event_by_ep[ep]] if ep in prev_event_by_ep else []
        prev_event_by_ep[ep] = event_id

        events.append(
            {
                "event_id": event_id,
                "asset_id": aid,
                "episode": ep,
                "source_in_ms": s_in,
                "source_out_ms": s_out,
                "source_in_pts": int(shot["source_in_pts"]),
                "source_out_pts": int(shot["source_out_pts"]),
                "duration_ms": int(s_out - s_in),
                "shot_ids": [sid],
                "evidence_ids": ev_ids,
                "frame_ids": [cf["frame_id"] for cf in cited_frames],
                "frames": cited_frames,
                "characters": characters,
                "action": action,
                "dialogue": dialogue,
                "asr_text": asr_text,
                "ocr_text": ocr_text,
                "visual_observation": visual_obs_text,
                "cause": cause,
                "effect": effect,
                "unresolved_question": unresolved,
                "prerequisite_event_ids": prereq,
                "has_dialogue": bool(dialogue),
                "has_vision": bool(s_obs),
                "needs_review": needs_review,
                "conflicts": conflicts,
                "confidence": confidence,
                "scores": {
                    "mainline_relevance": round(mainline_rel, 4),
                    "conflict": round(conflict_score, 4),
                    "information_gain": round(info_gain, 4),
                    "redundancy_penalty": round(redundancy, 4),
                    "total": total_score,
                },
                "playback": _asset_playback(project_id, aid, s_in, s_out, thumb),
            }
        )

    # 3. Rank highlights (精彩点) with explicit Chinese selection reasons.
    ranked = sorted(events, key=lambda e: (-e["scores"]["total"], e["episode"], e["source_in_ms"]))
    highlights: list[dict] = []
    for rank, ev in enumerate(ranked, 1):
        reasons: list[str] = []
        if ev["has_vision"] and not ev["has_dialogue"]:
            reasons.append("无对白视觉动作证据")
        elif ev["has_vision"]:
            reasons.append("调用方读帧确认画面变化")
        if ev["scores"]["conflict"] >= 0.3:
            reasons.append("包含关键冲突或动作转折")
        if ev["unresolved_question"]:
            reasons.append("携带未决悬念线索")
        if ev["characters"]:
            reasons.append(f"涉及人物：{'、'.join(ev['characters'][:3])}")
        if ev["dialogue"]:
            reasons.append("含原片关键对白/字幕")
        if ev["needs_review"]:
            reasons.append("存在待核对证据冲突")
        if not reasons:
            reasons.append("主线镜头候选")

        highlights.append(
            {
                "highlight_id": f"hl-{rank:03d}",
                "event_id": ev["event_id"],
                "rank": rank,
                "score": ev["scores"]["total"],
                "asset_id": ev["asset_id"],
                "episode": ev["episode"],
                "source_in_ms": ev["source_in_ms"],
                "source_out_ms": ev["source_out_ms"],
                "shot_ids": ev["shot_ids"],
                "evidence_ids": ev["evidence_ids"],
                "frame_ids": ev["frame_ids"],
                "frames": ev["frames"],
                "summary": ev["action"],
                "reason": "；".join(reasons),
                "confidence": ev["confidence"],
                "needs_review": ev["needs_review"],
                "conflicts": ev["conflicts"],
                "playback": ev["playback"],
            }
        )

    return {
        "schema_version": 1,
        "project_id": project_id,
        "summary": {
            "total_shots": len(shots_ordered),
            "total_frames": len(frames),
            "asr_segments": len(asr_segments),
            "subtitle_tracks": len(active_tracks),
            "vision_observations": len(observations),
            "events": len(events),
            "highlights": len(highlights),
            "needs_review_count": sum(1 for e in events if e["needs_review"]),
            "characters": extract_zh_names([e["action"] for e in events], [c for e in events for c in e["characters"]]),
        },
        "evidence": evidence_items,
        "events": events,
        "highlights": highlights,
    }
