import { useEffect, useState } from "react";
import type { Asset, Box, Clip, Draft, Evidence, Outro, Rect, Segment, Track } from "./project";
import { json, projectId, projectPath, request, RequestError, seconds } from "./project";
import { assetName, MediaViewer } from "./media";
import type { Playback } from "./media";

type Operation =
  | { op: "add"; segment: Segment }
  | { op: "delete"; segment_id: string }
  | { op: "move"; segment_id: string; before: string | null }
  | { op: "replace_text"; segment_id: string; text: string }
  | { op: "set_mode"; segment_id: string; mode: Segment["mode"] }
  | ({ op: "set_source"; segment_id: string } & Clip)
  | { op: "set_boxes"; segment_id: string; boxes: Box[] }
  | { op: "set_outro"; asset_id: string | null; audio?: Outro["audio"] };

type Edits = { draft: Draft; operations: Operation[] };
const editKey = "duanju:edits:" + projectId;

function revise(draft: Draft, change: Operation): Draft {
  const segments = draft.segments.map(item => ({...item}));
  if (change.op === "add") return {...draft, segments: [...segments, change.segment]};
  if (change.op === "set_outro") return {
    ...draft, outro: change.asset_id ? {asset_id: change.asset_id, audio: change.audio || "keep"} : null,
  };
  const index = segments.findIndex(item => item.segment_id === change.segment_id);
  if (index < 0) return draft;
  const item = segments[index];
  switch (change.op) {
    case "delete":
      segments.splice(index, 1);
      break;
    case "move":
      if (change.before === change.segment_id) break;
      segments.splice(index, 1);
      segments.splice(change.before === null ? segments.length :
        segments.findIndex(segment => segment.segment_id === change.before), 0, item);
      break;
    case "replace_text":
      if (item.text !== change.text) {
        item.voice_asset_id = undefined;
        item.cues = undefined;
        item.text = change.text;
      }
      break;
    case "set_mode":
      item.mode = change.mode;
      break;
    case "set_boxes":
      item.boxes = change.boxes;
      break;
    case "set_source": {
      const {asset_id, source_in_ms, source_out_ms} = change;
      item.boxes = item.asset_id !== asset_id ? [] : item.boxes?.flatMap(box => {
        const start = Math.max(0, item.source_in_ms + box.start_ms - source_in_ms);
        const end = Math.min(source_out_ms - source_in_ms, item.source_in_ms + box.end_ms - source_in_ms);
        return start < end ? [{...box, start_ms: start, end_ms: end}] : [];
      });
      Object.assign(item, {asset_id, source_in_ms, source_out_ms});
      break;
    }
  }
  return {...draft, segments};
}

export function useDraft(remote?: Draft) {
  const [edits, setEdits] = useState<Edits | undefined>(() => {
    try { return JSON.parse(sessionStorage.getItem(editKey) || "null") || undefined; } catch { return undefined; }
  });
  const [saving, setSaving] = useState(false);
  const [result, setResult] = useState("");
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState<number>();
  const [saved, setSaved] = useState<Draft>();
  const latest = saved && (!remote || saved.revision > remote.revision) ? saved : remote;
  const draft = edits?.draft || latest;
  useEffect(() => {
    try {
      if (edits) sessionStorage.setItem(editKey, JSON.stringify(edits));
      else sessionStorage.removeItem(editKey);
    } catch { /* Editing still works when storage is disabled. */ }
  }, [edits]);

  function change(operation: Operation) {
    if (!draft || saving) return;
    setResult("");
    setError("");
    setEdits(previous => {
      const base = previous?.draft || draft;
      const operations = previous?.operations || [];
      const last = operations.at(-1);
      const replaces = last && last.op === operation.op && "segment_id" in last && "segment_id" in operation &&
        last.segment_id === operation.segment_id && ["replace_text", "set_boxes", "set_mode"].includes(last.op);
      return {draft: revise(base, operation), operations: [...(replaces ? operations.slice(0, -1) : operations), operation]};
    });
  }

  async function save() {
    if (!edits || saving) return;
    setSaving(true);
    setError("");
    try {
      const next = await request<Draft>(projectPath + "/draft",
        json("PATCH", {base_rev: edits.draft.revision, operations: edits.operations}));
      setSaved(next);
      setEdits(undefined);
      setConflict(undefined);
      setResult("已保存第 " + next.revision + " 版");
    } catch (failure) {
      setError((failure as Error).message);
      if (failure instanceof RequestError && failure.status === 409) setConflict(failure.fault.current_revision);
    } finally { setSaving(false); }
  }

  async function discard(refresh: () => Promise<unknown>) {
    setSaving(true);
    try {
      await refresh();
      setEdits(undefined);
      setConflict(undefined);
      setError("");
      setResult("");
    } finally { setSaving(false); }
  }

  const copy = () => navigator.clipboard.writeText(JSON.stringify({
    base_rev: edits?.draft.revision, operations: edits?.operations,
  }, null, 2));
  return {draft, latest, dirty: Boolean(edits), change, save, discard, copy, saving, result, error,
    conflict: conflict ?? (edits && latest && latest.revision > edits.draft.revision ? latest.revision : undefined)};
}

type Editor = ReturnType<typeof useDraft>;
type StoryProps = {
  editor: Editor;
  assets: Asset[];
  shots: Evidence[];
  selected?: string;
  select: (id: string) => void;
  play: (asset: Asset, clip?: Clip) => void;
  playback?: Playback;
};

function thumbnail(segment: Segment, shots: Evidence[]) {
  return shots.find(shot => shot.asset_id === segment.asset_id &&
    shot.source_out_ms > segment.source_in_ms && shot.source_in_ms < segment.source_out_ms)?.frames?.[0];
}

function CutTime({value, min, update}: {value: number; min: number; update: (value: number) => void}) {
  return <input key={value} type="number" min={min} defaultValue={value}
    onBlur={event => {
      const next = event.target.valueAsNumber;
      if (Number.isInteger(next) && next >= min && next !== value) update(next);
      else event.target.value = String(value);
    }}
    onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }} />;
}

export function DraftPanel({editor, assets, shots, selected, select, play, playback}: StoryProps) {
  const {draft, change} = editor;
  const sources = assets.filter(asset => asset.kind === "source");
  if (!draft) return null;
  const current = draft.segments.find(segment => segment.segment_id === selected) || draft.segments[0];
  const source = sources.find(asset => asset.id === current?.asset_id);
  const length = current ? current.source_out_ms - current.source_in_ms : 0;
  const voice = assets.find(asset => asset.id === current?.voice_asset_id);
  const changeSource = (clip: Clip) => change({op: "set_source", segment_id: current.segment_id, ...clip});

  function add() {
    const asset = source || sources[0];
    if (!asset?.duration_ms) return;
    const segment_id = "seg-" + crypto.randomUUID().slice(0, 12);
    change({op: "add", segment: {
      segment_id, asset_id: asset.id, source_in_ms: 0, source_out_ms: Math.min(8000, asset.duration_ms),
      mode: "original", text: "",
    }});
    select(segment_id);
  }

  return <div className="split editor-split">
    <section className="panel">
      <header className="panel-head"><h2>分镜顺序 <span className="count">{draft.segments.length}</span></h2>
        <button type="button" onClick={add} disabled={!sources.length || editor.saving}>＋ 添加分镜</button></header>
      {draft.segments.length === 0 && <p className="empty">原片就绪后可添加第一段分镜。</p>}
      <ol className="rows segments">
        {draft.segments.map((segment, index) => {
          const asset = sources.find(item => item.id === segment.asset_id);
          const frame = thumbnail(segment, shots);
          const hasIssue = segment.mode === "narration" && (!segment.voice_asset_id || !segment.cues?.length);
          return <li key={segment.segment_id} className={current?.segment_id === segment.segment_id ? "chosen" : ""}>
            <button type="button" className="row-select" onClick={() => select(segment.segment_id)}>
              <span className="thumb">{frame ? <img src={frame.url} alt="" loading="lazy" /> : <span aria-hidden="true">▷</span>}</span>
              <span><strong>{String(index + 1).padStart(2, "0")} · {segment.mode === "original" ? "原声" : "解说"}</strong>
                <small>{asset?.episode ? "第 " + asset.episode + " 集 · " : ""}
                  {seconds(segment.source_in_ms)}–{seconds(segment.source_out_ms)} 秒</small>
                {segment.text && <small className="ellipsis">{segment.text}</small>}
                {hasIssue && <small className="warning-text">待配音与字幕</small>}
              </span>
            </button>
            <div className="row-controls">
              <button type="button" title="上移" aria-label={"上移第 " + (index + 1) + " 段"} disabled={index === 0 || editor.saving}
                onClick={() => change({op: "move", segment_id: segment.segment_id, before: draft.segments[index - 1].segment_id})}>↑</button>
              <button type="button" title="下移" aria-label={"下移第 " + (index + 1) + " 段"} disabled={index === draft.segments.length - 1 || editor.saving}
                onClick={() => change({op: "move", segment_id: segment.segment_id, before: draft.segments[index + 2]?.segment_id || null})}>↓</button>
              <button type="button" title="删除" aria-label={"删除第 " + (index + 1) + " 段"} disabled={editor.saving}
                onClick={() => change({op: "delete", segment_id: segment.segment_id})}>×</button>
            </div>
          </li>;
        })}
      </ol>
    </section>
    {current && <section className="panel">
      <header className="panel-head"><h2>分镜设置</h2><button type="button" onClick={() => source && play(source, current)}
        disabled={!source}>▷ 回看切点</button></header>
      {playback && <MediaViewer playback={playback} />}
      <fieldset className="form" disabled={editor.saving}>
        <label>原片<select value={current.asset_id} onChange={event => {
          const asset = sources.find(item => item.id === event.target.value);
          if (asset?.duration_ms) changeSource({asset_id: asset.id, source_in_ms: 0,
            source_out_ms: Math.min(length, asset.duration_ms)});
        }}>{sources.map(asset => <option key={asset.id} value={asset.id}>{assetName(asset)}</option>)}</select></label>
        <div className="fields">
          <label>入点（毫秒）<CutTime min={0} value={current.source_in_ms}
            update={value => changeSource({asset_id: current.asset_id, source_in_ms: value,
              source_out_ms: current.source_out_ms})} /></label>
          <label>出点（毫秒）<CutTime min={1} value={current.source_out_ms}
            update={value => changeSource({asset_id: current.asset_id, source_in_ms: current.source_in_ms,
              source_out_ms: value})} /></label>
          <label>播放模式<select value={current.mode} onChange={event =>
            change({op: "set_mode", segment_id: current.segment_id, mode: event.target.value as Segment["mode"]})}>
            <option value="original">原画与原声</option><option value="narration">解说配音</option>
          </select></label>
        </div>
        <label>解说文案<textarea aria-label="解说文案" rows={4} value={current.text}
          onChange={event => change({op: "replace_text", segment_id: current.segment_id, text: event.target.value})} /></label>
        <div className="detail-line"><span>画面 {seconds(length)} 秒</span>
          <span>{voice?.duration_ms ? "配音 " + seconds(voice.duration_ms) + " 秒" : "无配音"}</span>
          {length <= 0 || length + current.source_in_ms > (source?.duration_ms || 0) ?
            <span className="warning-text">切点无效</span> : null}
          {voice?.duration_ms && voice.duration_ms > length + 1 ? <span className="warning-text">配音超过画面长度</span> : null}
        </div>
      </fieldset>
    </section>}
  </div>;
}

type MaskProps = StoryProps & {tracks: Track[]; jobs: {id: string; url: string; label: string}[];
  preview: (ids: string[]) => void; busy: boolean};

export function MaskPanel({editor, assets, selected, select, play, playback, tracks, jobs, preview, busy}: MaskProps) {
  const draft = editor.draft;
  const [drawing, setDrawing] = useState(false);
  if (!draft?.segments.length) return <p className="empty panel">添加分镜后可设置遮罩并试听。</p>;
  const index = Math.max(0, draft.segments.findIndex(item => item.segment_id === selected));
  const segment = draft.segments[index];
  const source = assets.find(asset => asset.id === segment.asset_id);
  const voice = assets.find(asset => asset.id === segment.voice_asset_id);
  const length = segment.source_out_ms - segment.source_in_ms;
  const boxes = segment.boxes || [];
  const writeBoxes = (next: Box[]) => editor.change({op: "set_boxes", segment_id: segment.segment_id, boxes: next});
  const newBox = (rect: Rect) => writeBoxes([...boxes, {start_ms: 0, end_ms: length, rect}]);
  function scanBoxes() {
    writeBoxes(tracks.filter(track => track.asset_id === segment.asset_id && !track.cleared)
      .flatMap(track => {
        const start_ms = Math.max(0, track.start_ms - segment.source_in_ms);
        const end_ms = Math.min(length, track.end_ms - segment.source_in_ms);
        return start_ms < end_ms ? [{start_ms, end_ms, rect: track.rect}] : [];
      }));
  }

  return <div className="split">
    <section className="panel">
      <header className="panel-head"><h2>配音和遮罩预览</h2></header>
      <MediaViewer playback={playback} tracks={tracks} boxes={boxes} editClip={segment}
        onBox={drawing && !editor.saving ? newBox : undefined} />
      <div className="form">
        <label>分镜<select aria-label="分镜" value={segment.segment_id} onChange={event => {
          select(event.target.value);
          setDrawing(false);
        }}>{draft.segments.map((item, i) => <option key={item.segment_id} value={item.segment_id}>
          第 {i + 1} 段 · {item.mode === "original" ? "原声" : "解说"}</option>)}</select></label>
        <div className="actions">
          <button type="button" disabled={!source} onClick={() => source && play(source, segment)}>回看原片</button>
          <button type="button" disabled={busy || editor.dirty} onClick={() => preview([segment.segment_id])}>▷ 试听本段</button>
          <button type="button" disabled={busy || editor.dirty || index + 1 >= draft.segments.length}
            onClick={() => preview([segment.segment_id, draft.segments[index + 1].segment_id])}>▷ 与下一段连播</button>
        </div>
        {editor.dirty && <small>保存编辑后即可生成试听。</small>}
        {voice && <audio src={voice.url} controls preload="metadata" aria-label="单独播放配音" />}
        {segment.cues?.map((cue, i) => <div className="detail-line" key={i}>
          <span>{seconds(cue.start_ms)}–{seconds(cue.end_ms)} 秒</span><span>{cue.text}</span></div>)}
        {jobs.map(job => <button key={job.id} type="button"
          onClick={() => play({id: job.id, kind: "segment_preview", revision: draft.revision, url: job.url, name: job.label})}>
          {job.label}</button>)}
      </div>
    </section>
    <section className="panel">
      <header className="panel-head"><h2>局部遮罩</h2><span className="muted">{boxes.length} 个</span></header>
      <div className="form">
        <div className="actions">
          <button type="button" disabled={!source || length <= 0 || editor.saving} aria-pressed={drawing}
            onClick={() => {
              if (!drawing && source) play(source, segment);
              setDrawing(!drawing);
            }}>{drawing ? "结束绘制" : "在画面上绘制"}</button>
          <button type="button" disabled={length <= 0 || editor.saving}
            onClick={() => newBox([.1, .73, .8, .15])}>添加框</button>
          <button type="button" disabled={!tracks.some(track => track.asset_id === segment.asset_id && !track.cleared &&
            track.start_ms < segment.source_out_ms && track.end_ms > segment.source_in_ms) || editor.saving}
            onClick={scanBoxes}>使用识别框</button>
        </div>
        <small>{segment.mode === "original" ? "原声段保留原画，遮罩仅用于解说段。" :
          "遮罩以校正后画面比例定位，时间相对本段入点。"}</small>
        {boxes.map((box, i) => {
          const update = (next: Box) => writeBoxes(boxes.map((item, at) => at === i ? next : item));
          return <fieldset className="box-form" key={i} disabled={editor.saving}>
            <legend>遮罩 {i + 1}</legend>
            <div className="fields">
              <label>开始（毫秒）<input type="number" min="0" value={box.start_ms}
                onChange={event => update({...box, start_ms: Number(event.target.value)})} /></label>
              <label>结束（毫秒）<input type="number" min="1" value={box.end_ms}
                onChange={event => update({...box, end_ms: Number(event.target.value)})} /></label>
            </div>
            <div className="fields">{["左", "上", "宽", "高"].map((label, axis) => <label key={label}>{label}（%）
              <input type="number" min="0" max="100" step="0.1" value={Math.round(box.rect[axis] * 1000) / 10}
                onChange={event => {
                  const rect: Rect = [...box.rect];
                  rect[axis] = Number(event.target.value) / 100;
                  update({...box, rect});
                }} />
            </label>)}</div>
            <button type="button" onClick={() => writeBoxes(boxes.filter((_, at) => at !== i))}>清除此框</button>
          </fieldset>;
        })}
      </div>
    </section>
  </div>;
}
