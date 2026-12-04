import { useState } from "react";
import type { Asset, Clip, Draft, Evidence, Job, ProjectEvent, Snapshot } from "./project";
import { explain, projectId, seconds } from "./project";
import { assetName } from "./media";

export const stages = [
  {id: "sources", label: "获取原片", description: "分集素材", icon: "▣"},
  {id: "evidence", label: "识别剧情", description: "对白、镜头与画面证据", icon: "◇"},
  {id: "draft", label: "编排分镜", description: "顺序、切点与解说词", icon: "≡"},
  {id: "voice", label: "配音字幕", description: "遮罩与分段试听", icon: "◉"},
  {id: "music", label: "配乐尾帧", description: "曲库、混音与片尾", icon: "♫"},
  {id: "export", label: "合成导出", description: "MP4、SRT 与草稿", icon: "↗"},
] as const;
export type Stage = typeof stages[number]["id"];

const stateNames: Record<string, string> = {
  idle: "等待", queued: "排队", running: "进行中", needs_input: "待处理", failed: "失败", succeeded: "完成",
  artifact_ready: "产物就绪", saved: "已保存", awaiting_caller: "等待读帧", complete: "已回传",
  subtitle_updated: "遮罩已更新", evidence_ready: "证据就绪", submitted: "已回传", claimed: "已领取",
  batch_claimed: "批次已领取", batch_submitted: "批次已回传", episode_frames_ready: "分集关键帧就绪",
};
export const stateName = (state: string) => stateNames[state] || state;
const jobStages: Record<string, Stage> = {
  import: "sources", analyze: "evidence", analysis: "evidence", vision: "evidence", draft: "draft",
  storyboard: "draft", tts: "voice", narration: "voice", segment_preview: "voice",
  music: "music", outro: "music", mix_preview: "music", export: "export",
};

export function projectStages(snapshot: Snapshot, draft: Draft, events: ProjectEvent[]) {
  const states: Record<Stage, string> = {
    sources: "idle", evidence: "idle", draft: draft.segments.length ? "succeeded" : "idle",
    voice: "idle", music: draft.music_selection || draft.outro ? "succeeded" : "idle", export: "idle",
  };
  const jobs: Partial<Record<Stage, Job>> = {};
  const narration = draft.segments.filter(segment => segment.mode === "narration");
  if (narration.length) states.voice =
    narration.every(segment => segment.voice_asset_id && segment.cues?.length) ? "succeeded" : "needs_input";
  for (const job of snapshot.jobs) {
    const stage = jobStages[job.kind];
    if (!stage) continue;
    if (job.kind !== "export" && ["voice", "music"].includes(stage) &&
      job.kind !== "outro" && job.revision !== draft.revision && !["queued", "running"].includes(job.state)) continue;
    jobs[stage] = job;
    states[stage] = job.state;
  }
  if (snapshot.analysis?.vision_state === "awaiting_caller_vision" ||
    snapshot.analysis?.vision_state === "needs_vision_input") states.evidence = "needs_input";
  const importJob = jobs.sources;
  const progress = events.findLast(event => event.job_id === importJob?.id && event.total != null);
  return {states, jobs, progress};
}

export function Badge({state}: {state: string}) {
  return <span className={"badge state-" + state}>{stateName(state)}</span>;
}

export function JobFailure({job, busy, retry, order}: {job: Job; busy: boolean; retry: () => void;
  order?: (value: {files: string[]} | {directory: string}) => void}) {
  const error = job.error || {};
  const candidates = error.candidates || [];
  const [paths, setPaths] = useState(candidates.map(candidate => candidate.path).join("\n"));
  const [directory, setDirectory] = useState("");
  const fixOrder = job.kind === "import" && job.state === "needs_input" && order &&
    ["EPISODE_ORDER_REQUIRED", "SOURCE_DIRECTORY_MISSING", "INVALID_FILE_SELECTION"].includes(error.code || "");
  return <section className="notice warning">
    <strong>{job.state === "failed" ? "任务失败" : "任务需要处理"}</strong>
    <p>{explain(error)}</p>
    {fixOrder && <form className="form" onSubmit={event => {
      event.preventDefault();
      const files = paths.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
      if (files.length) order({files});
      else if (directory.trim()) order({directory: directory.trim()});
    }}>
      <label>原片顺序（每行一个绝对路径）<textarea rows={Math.min(5, Math.max(2, candidates.length))}
        value={paths} onChange={event => setPaths(event.target.value)} /></label>
      {!paths.trim() && <label>或填写素材目录<input value={directory} onChange={event => setDirectory(event.target.value)} /></label>}
      <button type="submit" disabled={busy || (!paths.trim() && !directory.trim())}>确认素材并继续</button>
    </form>}
    {!fixOrder && <button type="button" disabled={busy} onClick={retry}>重试任务</button>}
  </section>;
}

export function SourceList({assets, active, play, progress}: {assets: Asset[]; active?: string;
  play: (asset: Asset) => void; progress?: ProjectEvent}) {
  return <section className="panel">
    <header className="panel-head"><h2>分集素材 <span className="count">{assets.length}</span></h2></header>
    {progress?.total && <div className="import-progress"><progress value={progress.completed || 0} max={progress.total} />
      <small>已导入 {progress.completed || 0} / {progress.total} {progress.unit === "files" ? "个文件" : "集"}</small></div>}
    {!assets.length && <p className="empty">原片就绪后可按集播放。</p>}
    <ol className="rows">{assets.map(asset => <li key={asset.id} className={asset.url === active ? "chosen" : ""}>
      <button type="button" className="row-select" onClick={() => play(asset)}>
        <span className="episode">{String(asset.episode).padStart(2, "0")}</span>
        <span><strong>{assetName(asset)}</strong><small>第 {asset.episode} 集 · {seconds(asset.duration_ms || 0)} 秒</small></span>
        <span className="row-play" aria-hidden="true">▷</span>
      </button></li>)}</ol>
  </section>;
}

export function EvidenceList({items, play, label}: {items: Evidence[]; play: (clip: Clip) => void; label: string}) {
  return <section className="panel evidence-list">
    <header className="panel-head"><h2>{label} <span className="count">{items.length}</span></h2></header>
    {!items.length && <p className="empty">暂无可回看的{label}。</p>}
    <ol className="rows">{items.map((item, index) => <li key={index}>
      <button type="button" className="evidence-item" onClick={() => play(item)}>
        <span className="evidence-meta">第 {item.episode} 集 · {seconds(item.source_in_ms)}–{seconds(item.source_out_ms)} 秒
          {typeof item.confidence === "number" && " · 置信度 " + Math.round(item.confidence * 100) + "%"}
          {item.needs_review && <span className="warning-text"> · 待核对</span>}</span>
        <strong>{item.summary || item.text || item.action || item.observation?.observation || "镜头回看"}</strong>
        {item.reason && <small>{item.reason}</small>}
      </button>
      {Boolean(item.frames?.length) && <div className="frame-links">
        {item.frames?.slice(0, 4).map(frame => <a href={frame.url} key={frame.frame_id} target="_blank" rel="noreferrer"
          title={seconds(frame.source_ms) + " 秒 · 打开证据帧"}><img src={frame.url} loading="lazy"
            alt={"原片 " + seconds(frame.source_ms) + " 秒的关键帧"} /></a>)}
      </div>}
    </li>)}</ol>
  </section>;
}

export function VisionStatus({analysis}: {analysis: NonNullable<Snapshot["analysis"]>}) {
  const {counts, vision_state} = analysis;
  const waiting = ["awaiting_caller_vision", "needs_vision_input"].includes(vision_state);
  return <section className={"notice " + (waiting ? "warning" : "")}>
    {waiting && <><strong>等待调用方智能体读帧</strong>
      <p>从 CLI 领取下一批并回传观察，已提交的批次会保留。</p>
      <code className="command">duanju vision next {projectId} --json</code></>}
    <p>{counts.shots} 个镜头 · {counts.frames} 张关键帧 · {counts.asr_segments} 句对白 · 已回传 {
      counts.vision_batches_submitted}/{counts.vision_batches_total} 批</p>
    {analysis.batches.filter(batch => batch.report_code).map(batch => <small key={batch.batch_id}>
      {batch.batch_id} · {explain({code: batch.report_code})}</small>)}
  </section>;
}

export function ExportPanel({snapshot, draft, busy, submit, retry}: {snapshot: Snapshot; draft: Draft; busy: boolean;
  submit: (revision: number) => void; retry: (job: Job) => void}) {
  const [version, setVersion] = useState("");
  const revision = version ? Number(version) : draft.revision;
  const jobs = snapshot.jobs.filter(job => job.kind === "export").toReversed();
  const total = draft.segments.reduce((sum, segment) => sum + segment.source_out_ms - segment.source_in_ms, 0);
  const tail = snapshot.artifacts.find(asset => asset.id === draft.outro?.asset_id)?.duration_ms || 0;
  const kinds: Record<string, string> = {mp4: "播放 MP4", srt: "打开 SRT", draft_json: "打开草稿 JSON"};
  return <div className="stack">
    <section className="panel">
      <header className="panel-head"><h2>导出指定版本</h2></header>
      <form className="form" onSubmit={event => {event.preventDefault(); submit(revision);}}>
        <div className="metrics"><span>正文 <strong>{seconds(total)} 秒</strong></span>
          <span>尾帧 <strong>{seconds(tail)} 秒</strong></span>
          <span>预计成片 <strong>{seconds((total + tail) / 1.1)} 秒</strong></span></div>
        <div className="actions align-end"><label>已保存版本
          <input type="number" min="1" max={draft.revision} value={version} placeholder={String(draft.revision)}
            onChange={event => setVersion(event.target.value)} /></label>
          <button type="submit" className="primary" disabled={busy || !revision}>开始导出</button></div>
        <small>也可用 CLI 导出同一版本</small>
        <code className="command">duanju export {projectId} --rev {revision} --wait --json</code>
      </form>
    </section>
    <section className="panel">
      <header className="panel-head"><h2>导出历史 <span className="count">{jobs.length}</span></h2></header>
      {!jobs.length && <p className="empty">完成导出后可在这里打开三个产物。</p>}
      <ul className="rows exports">{jobs.map(job => {
        const artifacts = snapshot.artifacts.filter(asset => asset.id.startsWith(job.id + "-") && asset.kind in kinds);
        return <li key={job.id}>
          <div className="export-row"><strong>第 {job.revision} 版</strong><Badge state={job.state} />
            {job.result?.measured_duration_ms && <span className="muted">实测 {seconds(job.result.measured_duration_ms)} 秒</span>}</div>
          {Boolean(artifacts.length) && <div className="actions">{artifacts.map(artifact =>
            <a className="button" href={artifact.url} target="_blank" rel="noreferrer" key={artifact.id}>{kinds[artifact.kind]} ↗</a>)}</div>}
          {job.error && <JobFailure key={job.id + job.error.code} job={job} busy={busy} retry={() => retry(job)} />}
        </li>;
      })}</ul>
    </section>
  </div>;
}
export function MusicPanel({draft, assets, busy, select, upload, open}: {draft: Draft; assets: Asset[]; busy: boolean;
  select: (asset: string | null, audio?: "keep" | "mute") => void; upload: (file: File) => void; open: (asset: Asset) => void}) {
  const choices = assets.filter(asset => asset.kind === "outro");
  const current = choices.find(asset => asset.id === draft.outro?.asset_id);
  return <div className="stack">
    <section className="panel">
      <header className="panel-head"><h2>尾帧素材</h2>
        {current && <button type="button" onClick={() => open(current)}>▷ 打开尾帧</button>}</header>
      <div className="form">
        <div className="fields">
          <label>尾帧<select aria-label="尾帧" value={draft.outro?.asset_id || ""} onChange={event => select(event.target.value || null, "keep")}>
            <option value="">无尾帧</option>
            {choices.map(asset => <option key={asset.id} value={asset.id}>{assetName(asset)} · {seconds(asset.duration_ms || 0)} 秒</option>)}
          </select></label>
          <label>尾帧音轨<select value={draft.outro?.audio || "keep"} disabled={!current}
            onChange={event => select(current?.id || null, event.target.value as "keep" | "mute")}>
            <option value="keep">保留尾帧原声</option><option value="mute">尾帧静音</option>
          </select></label>
        </div>
        <label>导入尾帧视频<input type="file" accept=".mp4,.mov,.mkv,.avi,.m4v,.webm,.ts" disabled={busy}
          onChange={event => {
            const file = event.target.files?.[0];
            if (file) upload(file);
            event.target.value = "";
          }} /></label>
      </div>
    </section>
    <section className="panel music-frame">
      <header className="panel-head"><h2>曲库与混音</h2>
        <a href={"/workbench/music?project=" + encodeURIComponent(projectId)} target="_blank" rel="noreferrer">独立打开 ↗</a>
      </header>
      <iframe title="四类曲库与混音试听" src={"/workbench/music?project=" + encodeURIComponent(projectId)} />
    </section>
  </div>;
}
