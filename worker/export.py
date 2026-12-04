"""Translate the immutable service revision into the renderer v1 input."""
from api.store import Problem
from render import RenderError, render_snapshot
from worker import PREVIEW_JOBS


def render_job(ctx, payload):
    draft = payload["draft"]
    preview = ctx.kind in PREVIEW_JOBS
    if ctx.kind != "segment_preview" and draft.get("generation"):
        from timeline.diagnostics import diagnose
        report = diagnose(draft)
        if not report["exportable"]:
            raise Problem(422, "DRAFT_NOT_EXPORTABLE", diagnostics=report)
    assets = {a["id"]: a for a in draft["assets"]}
    sources = [a for a in assets.values() if a.get("kind", "source") == "source"]
    if not sources:
        raise Problem(422, "NO_SOURCE_ASSETS")
    config = draft["config"].copy()
    outro_requested = config.pop("outro_path", None)
    if outro_requested and "outro" not in draft:
        raise Problem(422, "OUTRO_NOT_IN_REVISION")
    if payload.get("music_revision") and payload["music_revision"] != draft.get("music_revision"):
        raise Problem(422, "MUSIC_REVISION_NOT_IN_DRAFT")
    for segment in draft["segments"]:
        if segment["mode"] == "narration" and not (segment.get("voice_asset_id") and segment.get("cues")):
            raise Problem(422, "NARRATION_INPUT_REQUIRED", segment_id=segment["segment_id"])
    snapshot = {**draft, "assets": assets, "canvas_asset_id": min(sources, key=lambda a: a["episode"])["id"],
                "config": config, "render": {**draft.get("render", {}), **payload["render_params"]}}
    output = ctx.root / ("previews" if preview else "exports")
    job_dir = output / str(ctx.revision) / ctx.job_id
    bundle = job_dir / "media"
    # Leave previous files readable while a damaged registered bundle is rebuilt.
    if any(not a["ready"] and a["id"].startswith(ctx.job_id + "-") for a in ctx.artifacts().values()):
        bundle = job_dir / ctx.owner[:12]
    try:
        result = render_snapshot(snapshot, project_root=ctx.root, output_root=output,
                                 publish_to=bundle, revision=ctx.revision, preview=preview)
        if preview:
            result.pop("srt")
            result.pop("draft_json")
            result["preview_url"] = f"/projects/{ctx.project_id}/artifacts/{ctx.job_id}-{ctx.kind}"
            if ctx.kind == "segment_preview":
                result["segments"] = [segment["segment_id"] for segment in draft["segments"]]
        return result
    except RenderError as exc:
        raise Problem(422, "RENDER_ERROR", message=str(exc)) from exc
