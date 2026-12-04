import { useEffect, useRef, useState } from "react";
import type { Asset, Box, Clip, Rect, Track } from "./project";
import { seconds } from "./project";

export type Playback = { url: string; label: string; clip?: Clip; stamp: number; autoplay?: boolean };
type Props = {
  playback?: Playback;
  tracks?: Track[];
  boxes?: Box[];
  editClip?: Clip;
  onBox?: (rect: Rect) => void;
};

export function MediaViewer({playback, tracks = [], boxes = [], editClip, onBox}: Props) {
  const player = useRef<HTMLVideoElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  const drag = useRef<[number, number] | null>(null);
  const [pending, setPending] = useState<Rect>();
  const [position, setPosition] = useState(0);
  const [error, setError] = useState("");
  const [area, setArea] = useState({width: 0, height: 0});
  const stop = useRef<number | undefined>(undefined);
  const clip = playback?.clip;
  const active = clip ? tracks.filter(track => track.asset_id === clip.asset_id && !track.cleared &&
    position >= track.start_ms && position < track.end_ms) : [];
  const editing = editClip && clip?.asset_id === editClip.asset_id;
  const shown = editing ? boxes.filter(box => position - editClip.source_in_ms >= box.start_ms &&
    position - editClip.source_in_ms < box.end_ms) : active;

  function resize() {
    const video = player.current;
    if (!video?.videoWidth || !inner.current) return;
    const {clientWidth, clientHeight} = inner.current;
    const scale = Math.min(clientWidth / video.videoWidth, clientHeight / video.videoHeight);
    setArea({width: video.videoWidth * scale, height: video.videoHeight * scale});
  }

  useEffect(() => {
    if (!inner.current) return;
    const observer = new ResizeObserver(resize);
    observer.observe(inner.current);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const video = player.current;
    if (!video || !playback) return;
    setPosition(playback.clip?.source_in_ms || 0);
    setError("");
    const seek = () => {
      if (playback.clip) {
        const { source_in_ms, source_out_ms } = playback.clip;
        video.currentTime = source_in_ms / 1000;
        stop.current = source_out_ms;
      }
      if (playback.clip || playback.autoplay) {
        void video.play().catch(() => { /* The controls remain available for manual playback. */ });
      }
    };
    stop.current = undefined;
    if (video.readyState >= 1) seek();
    else video.addEventListener("loadedmetadata", seek, {once: true});
    return () => video.removeEventListener("loadedmetadata", seek);
  }, [playback?.url, playback?.stamp, playback?.autoplay, clip?.source_in_ms, clip?.source_out_ms]);

  function updateTime() {
    const video = player.current;
    if (!video) return;
    const now = Math.round(video.currentTime * 1000);
    setPosition(now);
    if (stop.current !== undefined && now >= stop.current) {
      video.pause();
      stop.current = undefined;
    }
  }

  function point(event: React.PointerEvent): [number, number] {
    const bounds = event.currentTarget.getBoundingClientRect();
    const clamp = (n: number) => Math.round(Math.max(0, Math.min(1, n)) * 1000) / 1000;
    return [clamp((event.clientX - bounds.left) / bounds.width), clamp((event.clientY - bounds.top) / bounds.height)];
  }

  function rectangle(event: React.PointerEvent): Rect | undefined {
    if (!drag.current) return;
    const [x0, y0] = drag.current;
    const [x, y] = point(event);
    return [Math.min(x, x0), Math.min(y, y0), Math.abs(x - x0), Math.abs(y - y0)];
  }

  return <section className="viewer" aria-label="媒体播放器">
    <div className="viewer-screen" ref={inner}>
      {playback ? <>
        <video ref={player} src={playback.url} preload="metadata" playsInline controls
          onLoadedMetadata={resize} onTimeUpdate={updateTime}
          onError={() => setError("无法播放此文件。可在新标签页打开原文件，或重试生成产物。")} />
        <div className={"frame-overlay" + (editing && onBox ? " drawing" : "")} style={area}
          onPointerDown={event => {
            if (!editing || !onBox) return;
            event.currentTarget.setPointerCapture(event.pointerId);
            player.current?.pause();
            drag.current = point(event);
          }}
          onPointerMove={event => setPending(rectangle(event))}
          onPointerCancel={() => { drag.current = null; setPending(undefined); }}
          onPointerUp={event => {
            const rect = rectangle(event);
            drag.current = null;
            setPending(undefined);
            if (rect && rect[2] >= .01 && rect[3] >= .01) onBox?.(rect);
          }}>
          {[...shown.map(box => box.rect), ...(pending ? [pending] : [])].map(([x, y, w, h], index) =>
            <span className="mask-box" key={index} style={{
              left: x * 100 + "%", top: y * 100 + "%", width: w * 100 + "%", height: h * 100 + "%",
            }} />)}
        </div>
      </> : <div className="video-empty"><span aria-hidden="true">▷</span><p>选择素材开始播放</p></div>}
    </div>
    <div className="viewer-caption">
      <span>{playback?.label || "预览播放器"}</span>
      {playback && <><span className="mono">{seconds(position)} 秒</span>
        <a href={playback.url} target="_blank" rel="noreferrer">打开文件 ↗</a></>}
    </div>
    {error && <div className="notice warning" role="status">{error}</div>}
  </section>;
}

export const assetName = (asset: Asset) => asset.name || asset.id;
