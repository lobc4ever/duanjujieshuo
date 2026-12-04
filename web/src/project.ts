import { useCallback, useEffect, useState } from "react";

export type Rect = [number, number, number, number];
export type Box = { start_ms: number; end_ms: number; rect: Rect };
export type Track = Box & { track_id: string; asset_id: string; text: string; cleared?: boolean };
export type Frame = { frame_id: string; source_ms: number; url: string };
export type Clip = { asset_id: string; source_in_ms: number; source_out_ms: number };
export type Segment = Clip & {
  segment_id: string;
  mode: "original" | "narration";
  text: string;
  role?: "opening" | "body" | "cliffhanger";
  voice_asset_id?: string;
  cues?: { start_ms: number; end_ms: number; text: string }[];
  boxes?: Box[];
};
export type Evidence = Clip & {
  episode: number;
  summary?: string;
  action?: string;
  text?: string;
  reason?: string;
  confidence?: number;
  needs_review?: boolean;
  frames?: Frame[];
  observation?: { observation: string };
};
export type Asset = {
  id: string;
  kind: string;
  name?: string;
  episode?: number;
  duration_ms?: number;
  revision: number;
  url: string;
};
export type Outro = { asset_id: string; audio: "keep" | "mute" };
export type Draft = {
  revision: number;
  segments: Segment[];
  outro?: Outro | null;
  music_selection?: { name?: string; category?: string; mode: string };
};
export type Fault = {
  code?: string;
  message?: string;
  segment_id?: string;
  current_revision?: number;
  file?: string;
  path?: string;
  candidates?: { path: string; episode: number }[];
};
export type Job = {
  id: string;
  kind: string;
  revision: number;
  state: string;
  error?: Fault | null;
  result?: { measured_duration_ms?: number; preview_url?: string; segments?: string[] } | null;
};
export type ProjectEvent = {
  seq: number; timestamp: number; stage: string; state: string;
  job_id?: string; completed?: number; total?: number; unit?: string; error_code?: string;
};
export type Snapshot = {
  project_id: string; revision: number; event_watermark: number;
  config: { style?: string; outro_path?: string }; draft: Draft; jobs: Job[]; artifacts: Asset[];
  analysis?: {
    analysis_id: string; job_id: string; vision_state: string;
    counts: { shots: number; frames: number; asr_segments: number; vision_batches_total: number;
      vision_batches_submitted: number };
    batches: { batch_id: string; state: string; report_code?: string }[];
  };
};

const params = new URLSearchParams(location.search);
export const projectId = params.get("project") || "";
export const projectPath = "/projects/" + encodeURIComponent(projectId);

const messages: Record<string, string> = {
  SESSION_REQUIRED: "工作台会话已过期。请用 CLI 的 duanju open 重新打开项目。",
  WORKBENCH_LINK_EXPIRED: "工作台链接已过期。请用 CLI 的 duanju open 生成新链接。",
  PROJECT_NOT_FOUND: "找不到项目。请检查 CLI 提供的项目链接。",
  REVISION_CONFLICT: "CLI 或另一个窗口已保存新版本。请先核对最新分镜，再重新提交。",
  EPISODE_ORDER_REQUIRED: "集号重复或缺少第一集。请按正确顺序确认素材。",
  SOURCE_FILE_UNAVAILABLE: "无法读取原片。请恢复该本地文件，再重试导入。",
  SOURCE_DIRECTORY_MISSING: "找不到素材目录。请填写有效的本地目录后重新导入。",
  INVALID_FILE_SELECTION: "请填写至少一个素材路径，并去除重复项。",
  MEDIA_PROBE_FAILED: "文件无法解码。请更换为可播放的视频或音频。",
  FFPROBE_MISSING: "本地服务找不到 FFprobe。请安装 FFmpeg 或配置 DUANJU_FFPROBE，再重启服务。",
  EMPTY_DRAFT: "请先添加并保存分镜。",
  INVALID_SOURCE_INTERVAL: "切点超出原片时长，或出点早于入点。请检查该段。",
  INVALID_BOX_INTERVAL: "遮罩的结束时间须晚于开始时间，并落在该段时长内。",
  NARRATION_INPUT_REQUIRED: "解说段缺少配音或句级字幕。请生成配音，或将该段切换为原声后再预览。",
  OUTRO_FORMAT_UNSUPPORTED: "请选择可播放的本地视频文件。",
  OUTRO_FILE_TOO_LARGE: "尾帧文件不能超过 512 MiB。",
  OUTRO_FILE_EMPTY: "尾帧文件为空。请重新选择。",
  OUTRO_UPLOAD_TIMEOUT: "上传超时。请重新选择尾帧文件。",
  OUTRO_UPLOAD_MISSING: "尾帧文件丢失或已改变。请重新上传。",
  OUTRO_ASSET_NOT_FOUND: "找不到尾帧素材。请重新上传或选择其他尾帧。",
  PREVIEW_SEGMENTS_NOT_ADJACENT: "请重新选择同一版本内的相邻分镜。",
  VISION_INPUT_UNAVAILABLE: "调用方暂时无法读帧。恢复后可从 CLI 继续领取同一批次。",
  ARTIFACT_MISSING: "产物文件缺失。请重试生成此产物。",
};

export function explain(error: Fault) {
  const message = (error.code && messages[error.code]) || error.message || error.code || "操作失败，请重试。";
  return [message, error.segment_id && "段 " + error.segment_id, error.file || error.path].filter(Boolean).join(" · ");
}

export class RequestError extends Error {
  constructor(readonly status: number, readonly fault: Fault) {
    super(explain(fault));
  }
}

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options);
  if (response.status === 204) return undefined as T;
  const data = await response.json().catch(() => undefined);
  if (!response.ok) {
    throw new RequestError(response.status, data?.code ? data : {
      message: response.status === 422 ? "输入格式无效，请检查时间或填写内容。" : "请求失败（" + response.status + "）。",
    });
  }
  return data;
}

export function json(method: string, data: unknown): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}

export function useProject() {
  const cacheKey = "duanju:events:" + projectId;
  const [events, setEvents] = useState<ProjectEvent[]>(() => {
    try { return JSON.parse(sessionStorage.getItem(cacheKey) || "[]"); } catch { return []; }
  });
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    try { sessionStorage.setItem(cacheKey, JSON.stringify(events)); } catch { /* Optional history cache. */ }
  }, [cacheKey, events]);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const data = await request<Snapshot>(projectPath, {signal});
    if (!signal?.aborted) {
      setSnapshot(previous => previous && previous.event_watermark > data.event_watermark ? previous : data);
      setError("");
    }
    return data;
  }, []);

  useEffect(() => {
    if (!projectId) return;
    const lifetime = new AbortController();
    const {signal} = lifetime;
    let stream: EventSource | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const report = (failure: unknown) => {
      if (!signal.aborted) setError(failure instanceof Error ? failure.message : String(failure));
    };
    const queueRefresh = () => {
      if (timer !== undefined) return;
      timer = setTimeout(() => {
        timer = undefined;
        refresh(signal).catch(report);
      }, 120);
    };
    async function listen() {
      const ticket = location.hash.slice(1);
      let expired = false;
      if (ticket) {
        history.replaceState(null, "", location.pathname + location.search);
        try {
          await request("/session", {method: "POST", headers: {Authorization: "Bearer " + ticket}, signal});
        } catch (failure) {
          if (!(failure instanceof RequestError) || failure.status !== 401) throw failure;
          expired = true;
        }
      }
      const initial = await refresh(signal).catch(failure => {
        if (expired && failure instanceof RequestError && failure.status === 401) {
          throw new RequestError(401, {code: "WORKBENCH_LINK_EXPIRED"});
        }
        throw failure;
      });
      if (signal.aborted) return;
      let cursor = 0;
      try {
        const history = JSON.parse(sessionStorage.getItem(cacheKey) || "[]") as ProjectEvent[];
        cursor = history.at(-1)?.seq || 0;
      } catch { /* Start at the beginning when storage is unavailable. */ }
      if (cursor > initial.event_watermark) {
        cursor = 0;
        setEvents([]);
      }
      stream = new EventSource(projectPath + "/events?after=" + cursor);
      stream.onopen = () => { setConnected(true); queueRefresh(); };
      stream.onerror = () => { setConnected(false); queueRefresh(); };
      stream.onmessage = ({data}) => {
        const event = JSON.parse(data) as ProjectEvent;
        if (event.seq <= cursor) return;
        cursor = event.seq;
        setEvents(previous => [...previous, event].slice(-150));
        if (event.seq > initial.event_watermark) queueRefresh();
      };
    }
    listen().catch(report);
    return () => {
      lifetime.abort();
      stream?.close();
      clearTimeout(timer);
    };
  }, [cacheKey, refresh, reload]);

  return { snapshot, events, connected, error, refresh, reconnect: () => setReload(count => count + 1) };
}

export const seconds = (ms: number) => (ms / 1000).toFixed(2);
