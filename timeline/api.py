from fastapi import APIRouter
from pydantic import Field

from api.drafts import Strict
from api.store import current_draft, revision, tx
from analysis.vision import get_analysis_evidence
from timeline.diagnostics import diagnose
from timeline.jobs import queue_voice, start_compose
from timeline.writing import PRESETS, WrittenPlan, ledger_hash

router = APIRouter()


class SpeechSettings(Strict):
    voice: str = Field(default="", max_length=160)
    rate: int = Field(default=0, ge=-5, le=5)


class Compose(Strict):
    base_rev: int = Field(ge=0)
    plan: WrittenPlan | None = None
    style: str | None = Field(default=None, min_length=1, max_length=2000)
    tts: SpeechSettings | None = None


class Voice(Strict):
    revision: int = Field(ge=0)
    tts: SpeechSettings | None = None


@router.get("/projects/{pid}/writing")
def writing_packet(pid: str):
    ledger = get_analysis_evidence(pid)
    return dict(schema=WrittenPlan.model_json_schema(), evidence_hash=ledger_hash(ledger),
                presets=sorted(PRESETS), evidence=ledger,
                instructions="仅以本次证据写作。保留完整首集原声开场、正文原片、必要铺垫和末尾未决问题。"
                "按剧情顺序引用事件，人物用证据中的写法；不写未显示的动机，不引用悬念之后的结果。"
                "自定义风格写入 style；每个叙述段填写 text，可给至多两个 shorter_texts。源时码由服务解析。"
                "自由文案须逐段审片，引用校验不等于语义真实性保证。")


@router.post("/projects/{pid}/compose", status_code=202)
def compose(pid: str, body: Compose):
    return start_compose(pid, body.base_rev, body.plan.model_dump() if body.plan else None,
                         body.style, body.tts.model_dump() if body.tts else None)


@router.post("/projects/{pid}/voice", status_code=202)
def voice(pid: str, body: Voice):
    with tx(True) as db:
        draft = current_draft(db, pid, body.revision)
        return {"job_id": queue_voice(db, pid, draft, body.tts.model_dump() if body.tts else None),
                "base_revision": body.revision}


@router.get("/projects/{pid}/revisions/{rev}/diagnostics")
def diagnostics(pid: str, rev: int):
    with tx() as db:
        return diagnose(revision(db, pid, rev))
