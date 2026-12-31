import { useEffect, useLayoutEffect, useRef, useState } from "react";

export type Item = {
  message: number; asset: string | null; kind: "photo" | "video" | "gif" | "file" | "avatar";
  thumbnail: boolean; duration: number | null; name: string; movie: boolean;
};
export type Slide = Item & { url: string; origin: string };
export type Gallery = { channels: Slide[]; slides: Slide[]; open: (slide: Slide, button: HTMLButtonElement) => void };
const labels = { photo: "Фото", video: "Видео", gif: "GIF", file: "Файл", avatar: "Аватар" };

export function Preview({ slide, gallery }: { slide: Slide; gallery: Gallery }) {
  const [failed, fail] = useState(false);
  const { kind, url, thumbnail, duration, origin } = slide;
  if (!slide.asset) return <a className="chat-media" href={origin} target="_blank" rel="noreferrer">
    {slide.name || "Вложение"} · Открыть в Telegram ↗</a>;
  const poster = !failed && (thumbnail || kind === "photo");
  return <button type="button" className="chat-preview"
    aria-label={labels[kind] + " · Открыть вложение № " + slide.message}
    onClick={e => gallery.open(slide, e.currentTarget)}>
    {poster && <img src={url + (thumbnail ? "&thumbnail=true" : "")} loading="lazy" alt="" onError={() => fail(true)} />}
    {kind === "video" || kind === "gif" ? <>
      <span className="duration">{kind === "gif" ? "GIF" : duration == null ? "Видео" :
        Math.floor(duration / 60) + ":" + String(duration % 60).padStart(2, "0")}</span>
      <span className="play"><svg width="23" height="23" viewBox="0 0 24 24" aria-hidden="true">
        <path fill="currentColor" d="M6 4Q6 2 8 3L21 11Q23 12 21 13L8 21Q6 22 6 20Z"/>
      </svg></span>
    </> : failed && <span>Открыть фото</span>}
  </button>;
}

function Content({ slide }: { slide: Slide }) {
  const [zoom, setZoom] = useState(false);
  const frame = useRef<HTMLButtonElement>(null);
  const drag = useRef<{ x: number; y: number; left: number; top: number; moved: boolean } | null>(null);
  useLayoutEffect(() => {
    const node = frame.current;
    if (node && zoom) {
      node.scrollLeft = (node.scrollWidth - node.clientWidth) / 2;
      node.scrollTop = (node.scrollHeight - node.clientHeight) / 2;
    }
  }, [zoom]);
  const [failed, fail] = useState(false);
  const [attempt, retry] = useState(0);
  const [ready, loaded] = useState(false);
  if (failed) return <div className="viewer-error" role="status">Не удалось открыть вложение
    <button type="button" onClick={() => { retry(attempt + 1); fail(false); loaded(false); }}>Повторить</button>
  </div>;
  const animated = slide.kind === "gif";
  return <div className="viewer-stage" key={attempt}>
    {!ready && <span role="status">Загрузка…</span>}
    {slide.movie ? <video src={slide.url} controls autoPlay playsInline loop={animated} muted={animated}
      aria-label={labels[slide.kind]} onLoadedData={() => loaded(true)} onError={() => fail(true)} /> :
      <button type="button" ref={frame} className={zoom ? "magnified" : ""} aria-label={zoom ? "Уменьшить" : "Увеличить"}
        onPointerDown={e => {
          drag.current = null;
          if (!zoom || e.pointerType !== "mouse" || e.button !== 0) return;
          const node = e.currentTarget;
          node.setPointerCapture(e.pointerId);
          drag.current = { x: e.clientX, y: e.clientY, left: node.scrollLeft, top: node.scrollTop, moved: false };
        }}
        onPointerMove={e => {
          const start = drag.current;
          if (!start || !e.currentTarget.hasPointerCapture(e.pointerId)) return;
          const dx = e.clientX - start.x, dy = e.clientY - start.y;
          if (Math.abs(dx) + Math.abs(dy) > 4) start.moved = true;
          e.currentTarget.scrollTo(start.left - dx, start.top - dy);
        }}
        onClick={e => { if (!e.detail || !drag.current?.moved) setZoom(!zoom); drag.current = null; }}>
        <img draggable={false} src={slide.url} alt={labels[slide.kind]} onLoad={e => {
          const image = e.currentTarget;
          if (image.naturalWidth >= image.naturalHeight) image.classList.add("landscape");
          loaded(true);
        }} onError={() => fail(true)} />
      </button>}
  </div>;
}

export function Viewer({ slides, selected, close }: { slides: Slide[]; selected: Slide; close: () => void }) {
  const [position, move] = useState(slides.indexOf(selected));
  const back = useRef<HTMLButtonElement>(null);
  const slide = slides[position];
  useLayoutEffect(() => {
    if (document.activeElement === document.body || document.activeElement?.matches(":disabled")) {
      back.current?.focus({ preventScroll: true });
    }
  }, [position]);
  useEffect(() => {
    back.current?.focus({ preventScroll: true });
    back.current?.parentElement?.parentElement?.scrollIntoView({ block: "nearest" });
  }, []);
  useEffect(() => {
    function key(event: KeyboardEvent) {
      if (document.fullscreenElement || event.altKey || event.metaKey || event.ctrlKey) return;
      if (event.key === "Escape") close();
      else if (event.target instanceof HTMLVideoElement || !back.current?.closest(".chat-viewer")?.contains(event.target as Node)) return;
      else if (event.key === "ArrowRight") move(i => Math.min(slides.length - 1, i + 1));
      else if (event.key === "ArrowLeft") move(i => Math.max(0, i - 1));
      else return;
      event.stopPropagation();
      event.preventDefault();
    }
    document.addEventListener("keydown", key, true);
    return () => document.removeEventListener("keydown", key, true);
  }, [slides.length, close]);

  return <div className="chat-viewer" role="region" aria-label="Просмотр вложения">
    <div className="viewer-top">
      <button type="button" ref={back} onClick={close} aria-label="Назад к посту">←</button>
      <strong aria-live="polite">{labels[slide.kind]}{slides.length > 1 && " · " + (position + 1) + " из " + slides.length}</strong>
      <a href={slide.origin} target="_blank" rel="noreferrer" aria-label="Открыть публикацию в Telegram">↗</a>
    </div>
    <Content key={slide.url} slide={slide} />
    <div className="viewer-nav">
      {slides.length > 1 && <button type="button" aria-label="Предыдущее вложение" disabled={!position}
        onClick={() => move(position - 1)}>‹</button>}
      <a href={slide.origin} target="_blank" rel="noreferrer">Открыть в Telegram</a>
      {slides.length > 1 && <button type="button" aria-label="Следующее вложение" disabled={position === slides.length - 1}
        onClick={() => move(position + 1)}>›</button>}
    </div>
  </div>;
}
