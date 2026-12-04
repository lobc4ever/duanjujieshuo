from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.store import Problem


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Cue(Strict):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(min_length=1)


class Box(Strict):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    rect: list[float] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def check_rect(self):
        x, y, width, height = self.rect
        if not (0 <= x < x + width <= 1.000001 and 0 <= y < y + height <= 1.000001):
            raise ValueError("box must fit within the visible source picture")
        return self


class Segment(Strict):
    segment_id: str = Field(min_length=1, max_length=128)
    asset_id: str
    source_in_ms: int = Field(ge=0)
    source_out_ms: int = Field(gt=0)
    mode: Literal["original", "narration"] = "original"
    role: Literal["opening", "body", "cliffhanger"] = "body"
    text: str = ""
    event_ids: list[str] = Field(default_factory=list)
    voice_asset_id: str | None = None
    cues: list[Cue] = Field(default_factory=list)
    boxes: list[Box] = Field(default_factory=list)
    voice_gain_db: float = Field(default=0, ge=-90, le=30)
    source_gain_db: float = Field(default=-30, ge=-90, le=12)


class Operation(Strict):
    op: Literal["add", "delete", "move", "replace_text", "set_mode", "set_source", "set_boxes", "set_outro"]
    segment: Segment | None = None
    segment_id: str | None = None
    before: str | None = None
    text: str | None = None
    mode: Literal["original", "narration"] | None = None
    asset_id: str | None = None
    source_in_ms: int | None = None
    source_out_ms: int | None = None
    boxes: list[Box] | None = None
    audio: Literal["keep", "mute"] | None = None

    @model_validator(mode="after")
    def check_fields(self):
        required = {"add": {"segment"}, "delete": {"segment_id"}, "move": {"segment_id"},
                    "replace_text": {"segment_id", "text"}, "set_mode": {"segment_id", "mode"},
                    "set_source": {"segment_id", "asset_id", "source_in_ms", "source_out_ms"},
                    "set_boxes": {"segment_id", "boxes"}, "set_outro": set()}[self.op]
        allowed = required | {"op"} | ({"before"} if self.op in {"add", "move"} else set())
        if self.op == "set_outro":
            allowed |= {"asset_id", "audio"}
        if self.model_fields_set - allowed or any(getattr(self, k) is None for k in required):
            raise ValueError(f"invalid fields for {self.op}")
        return self


class Edit(Strict):
    base_rev: int = Field(ge=0)
    operations: list[Operation] = Field(min_length=1)


def apply(draft, patch, assets, outros=()):
    updated = deepcopy(draft)
    segments = updated["segments"]

    def index(sid):
        for i, segment in enumerate(segments):
            if segment["segment_id"] == sid:
                return i
        raise Problem(422, "SEGMENT_NOT_FOUND", segment_id=sid)

    for op in patch.operations:
        if op.op == "set_outro":
            if op.asset_id is not None and op.asset_id not in outros:
                raise Problem(422, "OUTRO_ASSET_NOT_FOUND")
            updated["outro"] = None if op.asset_id is None else {
                "asset_id": op.asset_id, "audio": op.audio or "keep",
            }
            continue
        if op.op == "add":
            item = op.segment.model_dump(exclude_none=True)
            if updated.get("generation"):
                item["text_origin"] = "manual"
            if any(s["segment_id"] == item["segment_id"] for s in segments):
                raise Problem(422, "DUPLICATE_SEGMENT", segment_id=item["segment_id"])
            segments.insert(len(segments) if op.before is None else index(op.before), item)
            continue
        i = index(op.segment_id)
        if op.op == "move":
            if op.segment_id != op.before:
                item = segments.pop(i)
                segments.insert(len(segments) if op.before is None else index(op.before), item)
        elif op.op == "delete":
            segments.pop(i)
        elif op.op == "replace_text":
            if segments[i]["text"] != op.text:
                segments[i].pop("voice_asset_id", None)
                segments[i].pop("cues", None)
                segments[i].pop("voice_duration_ms", None)
                segments[i]["text_origin"] = "manual"
            segments[i]["text"] = op.text
        elif op.op == "set_mode":
            segments[i]["mode"] = op.mode
        elif op.op == "set_boxes":
            segments[i]["boxes"] = [box.model_dump() for box in op.boxes]
            if updated.get("generation"):
                segments[i]["manual_boxes"] = True
        else:
            item = segments[i]
            if updated.get("generation") and not item.get("manual_boxes"):
                from analysis.events import segment_boxes_for_interval
                item["boxes"] = segment_boxes_for_interval(
                    updated["generation"]["evidence"].get("subtitle_tracks", []),
                    op.asset_id, op.source_in_ms, op.source_out_ms)
            elif "boxes" in item:
                boxes = []
                if item["asset_id"] == op.asset_id:
                    old_in = item["source_in_ms"]
                    for box in item["boxes"]:
                        start = max(0, old_in + box["start_ms"] - op.source_in_ms)
                        end = min(op.source_out_ms - op.source_in_ms, old_in + box["end_ms"] - op.source_in_ms)
                        if start < end:
                            boxes.append({**box, "start_ms": start, "end_ms": end})
                item["boxes"] = boxes
            item.update(asset_id=op.asset_id, source_in_ms=op.source_in_ms, source_out_ms=op.source_out_ms)
    for s in segments:
        if not 0 <= s["source_in_ms"] < s["source_out_ms"] <= assets.get(s["asset_id"], 0):
            raise Problem(422, "INVALID_SOURCE_INTERVAL", segment_id=s["segment_id"])
    for op in patch.operations:
        if op.op in {"add", "set_boxes"}:
            sid = op.segment.segment_id if op.op == "add" else op.segment_id
            item = next((segment for segment in segments if segment["segment_id"] == sid), None)
            if item and any(not 0 <= box["start_ms"] < box["end_ms"] <= item["source_out_ms"] - item["source_in_ms"]
                            for box in item.get("boxes", [])):
                raise Problem(422, "INVALID_BOX_INTERVAL", segment_id=sid)
    updated.update(parent_revision=patch.base_rev, revision=patch.base_rev + 1)
    return updated
