import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { DraftPanel, MaskPanel, useDraft } from "./draft";
import { assetName, MediaViewer } from "./media";
import type { Playback } from "./media";
import { json, projectId, projectPath, request, RequestError, seconds, useProject } from "./project";
import type { Asset, Clip, Evidence, Job, ProjectEvent, Track } from "./project";
import { Badge, EvidenceList, ExportPanel, JobFailure, MusicPanel,
  projectStages, SourceList, stages, stateName, VisionStatus } from "./stages";
import type { Stage } from "./stages";
import "./workbench.css";

const initialStep = new URLSearchParams(location.search).get("step");
const eventLabels: Record<string, string> = {
  import: "原片导入", analyze: "剧情分析", analysis: "剧情证据", vision: "画面读帧",
  draft: "分镜草稿", segment_preview: "分段试听", tts: "解说配音", outro: "尾帧导入",
  mix_preview: "混音试听", export: "合成导出",
};

function Activity({events}: {events: ProjectEvent[]}) {
  return <aside className="activity panel">
    <header className="panel-head"><h2>项目动态</h2></header>
    {!events.length && <p className="empty">等待任务事件。</p>}
    <ol className="activity-list">{events.slice(-24).reverse().map(event => <li key={event.seq}>
      <i className={"dot state-" + event.state} aria-hidden="true" />
      <div><strong>{eventLabels[event.stage] || event.stage}</strong><small>{stateName(event.state)}
        {event.total != null && " · " + (event.completed || 0) + "/" + event.total}</small></div>
      <time dateTime={new Date(event.timestamp * 1000).toISOString()}>
        {new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false}).format(event.timestamp * 1000)}
      </time>
    </li>)}</ol>
  </aside>;
}

function Header({connected, revision, ready}: {connected: boolean; revision?: number; ready: boolean}) {
  return <header className="topbar">
    <div className="brand"><div className="brand-mark" aria-hidden="true">▶</div><div><strong>短剧解说</strong><small>本地制作工作台</small></div></div>
    {ready && <div className="project-id"><span>项目</span> <code title={projectId}>{projectId.slice(0, 8)}</code></div>}
    <div className="top-right">
      {revision !== undefined && <span className="revision-chip">版本 <b>{revision}</b></span>}
      <span className="connection" role="status"><i className={"dot " + (connected ? "state-succeeded" : "")} />
        {connected ? "实时同步" : ready ? "正在重连" : "等待连接"}</span>
    </div>
  </header>;
}

const emptyEvidence = {highlights: [] as Evidence[], events: [] as Evidence[], asr_segments: [] as Evidence[]};
async function optional<T>(path: string, signal: AbortSignal): Promise<T | undefined> {
  try { return await request<T>(projectPath + path, {signal}); }
  catch (error) {
    if (!(error instanceof RequestError) || error.status !== 404) throw error;
  }
}

function App() {
  const {snapshot, events, connected, error, refresh, reconnect} = useProject();
  const editor = useDraft(snapshot?.draft);
  const [step, setStep] = useState<Stage>(stages.find(stage => stage.id === initialStep)?.id || "sources");
  const [evidenceTab, setEvidenceTab] = useState<"highlights" | "dialogue" | "shots">("highlights");
  const [playback, setPlayback] = useState<Playback>();
  const [selected, setSelected] = useState<string>();
  const [tracks, setTracks] = useState<Track[]>([]);
  const [shots, setShots] = useState<Evidence[]>([]);
  const [evidence, setEvidence] = useState(emptyEvidence);
  const [analysisError, setAnalysisError] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  const [previewJob, setPreviewJob] = useState<string>();
  const [tailPlayback, setTailPlayback] = useState<Playback>();

  const assets = snapshot?.artifacts || [];
  const sources = assets.filter(asset => asset.kind === "source").sort((a, b) => (a.episode || 0) - (b.episode || 0));
  const analysisId = snapshot?.analysis?.analysis_id;
  const analysisEvent = events.findLast(event => ["analyze", "analysis", "vision"].includes(event.stage))?.seq;
  const showAnalysis = step === "evidence" || step === "draft" || step === "voice";
  useEffect(() => {
    if (!analysisId || !showAnalysis) return;
    const lifetime = new AbortController();
    const {signal} = lifetime;
    Promise.all([
      optional<typeof emptyEvidence>("/analysis/evidence", signal),
      optional<{shots: Evidence[]}>("/analysis/shots", signal),
      optional<{tracks: Track[]}>("/analysis/subtitles", signal),
    ]).then(([bundle, shotIndex, subtitles]) => {
      if (signal.aborted) return;
      setEvidence(bundle || emptyEvidence);
      setShots(shotIndex?.shots || []);
      setTracks(subtitles?.tracks || []);
      setAnalysisError("");
    }).catch(error => { if (!signal.aborted) setAnalysisError((error as Error).message); });
    return () => lifetime.abort();
  }, [analysisId, analysisEvent, showAnalysis]);

  const pendingPreview = snapshot?.jobs.find(job => job.id === previewJob);
  const previewUrl = pendingPreview?.result?.preview_url;
  useEffect(() => {
    if (previewUrl && previewJob && step === "voice") {
      setPlayback({url: previewUrl, label: "分镜试听 · 1.10×", stamp: Date.now(), autoplay: true});
      setNotice("");
      setPreviewJob(undefined);
    } else if (pendingPreview?.error) {
      setNotice("");
    }
  }, [previewJob, previewUrl, step, pendingPreview?.error]);

  function navigate(stage: Stage) {
    setStep(stage);
    setPlayback(undefined);
    setTailPlayback(undefined);
    setNotice("");
    setFailure("");
    const url = new URL(location.href);
    url.searchParams.set("step", stage);
    history.replaceState(null, "", url);
  }

  function play(asset: Asset, clip?: Clip) {
    setPlayback({url: asset.url, label: assetName(asset), stamp: Date.now(), clip, autoplay: true});
  }

  function playEvidence(clip: Clip) {
    const source = sources.find(item => item.id === clip.asset_id);
    if (source) play(source, clip);
    else setFailure("原片尚未就绪，无法回看此证据。");
  }

  async function run<T>(action: () => Promise<T>, confirm: (result: T) => string) {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      const result = await action();
      setNotice(confirm(result));
      await refresh();
    } catch (error) {
      setFailure((error as Error).message);
    } finally { setBusy(false); }
  }

  function retry(job: Job) {
    void run(() => request("/jobs/" + job.id + "/retry", json("POST", {})), () => "任务已重新排队。");
  }

  if (!snapshot || !editor.draft || !editor.latest) {
    return <><Header connected={false} ready={false} />
      <main className="welcome panel"><h1>{projectId ? "打开项目" : "从 CLI 打开项目"}</h1>
        <p>{projectId ? error || "正在读取本地项目…" : "使用 duanju draft 建立项目，或用 duanju open 获取已有项目的链接。"}</p>
        {error && <button type="button" onClick={reconnect}>重新连接</button>}</main></>;
  }

  const {draft, latest} = editor;
  const {states, jobs, progress} = projectStages(snapshot, latest, events);
  const activeStage = stages.find(stage => stage.id === step)!;
  const activeJob = jobs[step];
  const currentPlayback = playback || (sources[0] && (step === "sources" || step === "evidence")
    ? {url: sources[0].url, label: assetName(sources[0]), stamp: 0} : undefined);
  const storyProps = {editor, assets, shots, selected, select: setSelected, play, playback};
  const bodyLength = latest.segments.reduce((sum, item) => sum + item.source_out_ms - item.source_in_ms, 0);
  const segmentJobs = snapshot.jobs.filter(job => job.kind === "segment_preview" && job.revision === draft.revision && job.result?.preview_url)
    .map(job => ({id: job.id, url: job.result!.preview_url!, label: (job.result?.segments?.length === 2 ? "打开连播试听" : "打开分段试听") +
      " · " + (job.result?.segments || []).map(id => "第 " + (draft.segments.findIndex(item => item.segment_id === id) + 1) + " 段").join("、")}));

  return <>
    <Header connected={connected} revision={latest.revision} ready />
    <div className="workspace">
      <aside className="sidebar">
        <h2>制作流程</h2>
        <nav aria-label="制作流程">{stages.map(stage =>
          <button type="button" key={stage.id} className={"step " + (stage.id === step ? "active" : "")}
            aria-current={stage.id === step ? "step" : undefined} onClick={() => navigate(stage.id)}>
            <span className="step-icon" aria-hidden="true">{stage.icon}</span>
            <span><strong>{stage.label}</strong><small>{stage.description}</small></span>
            <i className={"dot state-" + states[stage.id]} title={stateName(states[stage.id])} aria-label={stateName(states[stage.id])} />
          </button>)}</nav>
        <div className="sidebar-summary">
          <div><span>原片</span><strong>{sources.length} 集</strong></div>
          <div><span>正文</span><strong>{seconds(bodyLength)} 秒</strong></div>
          <div><span>配乐</span><strong title={latest.music_selection?.name}>{latest.music_selection?.name || "无配乐"}</strong></div>
        </div>
      </aside>
      <main className="main">
        <div className="section-head">
          <div><div className="title-line"><h1>{activeStage.label}</h1><Badge state={states[step]} /></div>
            <p>{activeStage.description}</p></div>
          <div className="actions save-actions">
            {editor.dirty && <span className="unsaved">第 {draft.revision} 版有编辑</span>}
            <button type="button" className="primary" disabled={!editor.dirty || editor.saving}
              onClick={() => {
                setNotice("");
                setFailure("");
                void editor.save().then(() => refresh()).catch(error => setFailure(error.message));
              }}>
              {editor.saving ? "正在保存…" : "保存编辑"}</button>
          </div>
        </div>
        {(failure || error || (editor.conflict === undefined && editor.error)) &&
          <div className="notice warning" role="alert">{failure || editor.error || error}</div>}
        {editor.conflict !== undefined && <div className="notice warning" role="status">
          <strong>发现第 {editor.conflict} 版，你的编辑仍保留在第 {draft.revision} 版。</strong>
          <p>可先复制冲突编辑，再加载最新版本并重新应用。</p>
          <div className="actions">
            <button type="button" onClick={() => editor.copy()
              .then(() => setNotice("已复制冲突编辑。")).catch(() => setFailure("无法写入剪贴板。"))}>复制冲突编辑</button>
            <button type="button" disabled={editor.saving}
              onClick={() => void editor.discard(refresh).catch(error => setFailure(error.message))}>
              放弃本地编辑并加载最新版本</button>
          </div>
        </div>}
        {(notice || editor.result) && <div className="notice success" role="status">{notice || editor.result}</div>}
        {activeJob?.error && step !== "export" && <JobFailure key={activeJob.id + activeJob.error.code}
          job={activeJob} busy={busy} retry={() => retry(activeJob)}
          order={value => void run(() => request(projectPath + "/selection", json("POST", value)), () => "已提交新的素材顺序。")} />}
        {step === "sources" && <div className="split media-split">
          <MediaViewer playback={currentPlayback} />
          <SourceList assets={sources} active={currentPlayback?.url} play={play} progress={progress} />
        </div>}
        {analysisError && showAnalysis && <div className="notice warning" role="alert">{analysisError}</div>}
        {step === "evidence" && <>
          {snapshot.analysis ? <VisionStatus analysis={snapshot.analysis} /> :
            <div className="notice"><button type="button" disabled={!sources.length || busy}
              onClick={() => void run(() => request(projectPath + "/analyze", json("POST", {})), () => "剧情分析已排队。")}>
              开始剧情分析</button></div>}
          <div className="split media-split">
            <MediaViewer playback={currentPlayback} tracks={tracks} />
            <div className="stack">
              <div className="tabs" aria-label="证据类型">
                {([["highlights", "精彩点"], ["dialogue", "对白"], ["shots", "镜头"]] as const).map(([id, label]) =>
                  <button type="button" key={id} aria-pressed={evidenceTab === id}
                    onClick={() => setEvidenceTab(id)}>{label}</button>)}
              </div>
              {evidenceTab === "highlights" && <EvidenceList items={evidence.highlights.length ? evidence.highlights : evidence.events}
                label="精彩点" play={playEvidence} />}
              {evidenceTab === "dialogue" && <EvidenceList items={evidence.asr_segments} label="对白" play={playEvidence} />}
              {evidenceTab === "shots" && <EvidenceList items={shots} label="镜头" play={playEvidence} />}
            </div>
          </div>
        </>}
        {step === "draft" && <DraftPanel {...storyProps} />}
        {step === "voice" && <MaskPanel {...storyProps} tracks={tracks} jobs={segmentJobs}
          busy={busy || ["queued", "running"].includes(pendingPreview?.state || "")}
          preview={ids => void run(
            () => request<{job_id: string}>(projectPath + "/music/previews", json("POST", {revision: draft.revision, segments: ids})),
            result => {setPreviewJob(result.job_id); return "试听已排队 · 第 " + draft.revision + " 版";},
          )} />}
        {step === "music" && <>
          {tailPlayback && <MediaViewer playback={tailPlayback} />}
          <MusicPanel draft={draft} assets={assets} busy={busy}
            select={(asset_id, audio) => editor.change({op: "set_outro", asset_id, audio})}
            upload={file => void run(() => request(projectPath + "/outros", {method: "POST",
              headers: {"X-Outro-Filename": encodeURIComponent(file.name)}, body: file}),
            () => "尾帧导入已提交，就绪后可在列表选择。")}
            open={asset => setTailPlayback({url: asset.url, label: assetName(asset), stamp: Date.now(), autoplay: true})} />
        </>}
        {step === "export" && <ExportPanel snapshot={snapshot} draft={latest} busy={busy} retry={retry}
          submit={revision => void run(() => request(projectPath + "/exports", json("POST", {revision})),
            () => "第 " + revision + " 版已排队导出。")} />}
      </main>
      <Activity events={events} />
    </div>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
