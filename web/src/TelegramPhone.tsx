import { Fragment, useState } from "react";
import { useLoad } from "./state";
import { Preview, Viewer, type Gallery, type Slide, type Item } from "./TelegramMedia";
import { formatted, type Entry } from "./ResearchTrial";
import "./telegram-phone.css";

export type Chat = { name: string; topic: number | null };
type Post = { source_entries?: Entry[]; origin: string; entry_ids: number[] };
const date = new Intl.DateTimeFormat("ru", { day: "numeric", month: "long", year: "numeric" });
const clock = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit" });
const external = { target: "_blank", rel: "noreferrer" };

function Message({ entry: m, gallery }: { entry: Entry; gallery: Gallery }) {
  const slide = gallery.slides.find(s => s.message === m.message_id);
  const channel = gallery.channels.find(s => s.message === m.message_id);
  const reply = "Ответ на № " + m.reply_to;
  return <div className="original-entry chat-message">
    {m.forwarded && (channel ? <div className="chat-forward">
      {channel.asset && <img src={channel.url} alt="" loading="lazy" onError={e => e.currentTarget.hidden = true} />}
      <span><small>Переслано из канала</small><bdi>{channel.name}</bdi></span>
    </div> : <div className="chat-forward">
      <svg width="17" height="16" viewBox="0 0 20 18" aria-hidden="true">
        <path fill="currentColor" d="M11 1v4C4 5 1 10 1 17c2-5 5-6 10-6v4l8-7Z"/>
      </svg>Пересланное сообщение</div>)}
    {m.reply_to != null && (m.reply_origin ?
      <a className="chat-reply" href={m.reply_origin} {...external}>{reply}</a>
      : <span className="chat-reply">{reply}</span>)}
    {slide ? <Preview slide={slide} gallery={gallery} /> : (m.has_photo || !m.body) && <a className="chat-media" href={m.origin} {...external}>
      {m.has_photo ? "Посмотреть фото в Telegram" : "Открыть оригинал в Telegram"} ↗</a>}
    {m.body && <p dir="auto">{formatted(m)}</p>}
    {m.transcript && <div className="chat-transcript"><strong>Распознанный текст</strong><p>{m.transcript}</p></div>}
    <a className="chat-stamp" href={m.origin} {...external}>
      <span className="sr-only">Telegram · </span>№ {m.message_id} · <time dateTime={m.occurred_at}>{clock.format(new Date(m.occurred_at))}</time>
    </a>
  </div>;
}

function Publication({ post, gallery }: { post: Post; gallery: Gallery }) {
  if (!post.source_entries?.length) return <div className="chat-message">
    <a href={post.origin} {...external}>Telegram · № {post.entry_ids.join(", ")}</a>
  </div>;
  return post.source_entries.map((m, i, entries) => {
    const day = date.format(new Date(m.occurred_at));
    return <Fragment key={m.message_id}>
      {(!i || day !== date.format(new Date(entries[i-1].occurred_at))) && <div className="chat-day">{day}</div>}
      <Message entry={m} gallery={gallery} />
    </Fragment>;
  });
}

export function TelegramPhone({ chat, current, repeat, family, source }: { family: string; source: string; chat?: Chat; current: Post; repeat?: Post }) {
  const name = chat?.name.trim() || "Telegram";
  const initials = name.split(/\s+/u).slice(0, 2).map(word => Array.from(word)[0]).join("").toLocaleUpperCase("ru");
  const path = "/research/" + family + "/media?source=" + source;
  const manifest = useLoad<{ items: Item[] }>(path);
  const [view, setView] = useState<{ slides: Slide[]; selected: Slide; button: HTMLButtonElement }>();
  const [avatarFailed, setAvatarFailed] = useState(false);
  const items = manifest.state === "ready" ? manifest.data.items : [];
  const entries = [...(current.source_entries || []), ...(repeat?.source_entries || [])];
  function asSlide(item: Item, origin: string): Slide {
    return { ...item, url: path + "&asset=" + item.asset, origin };
  }
  const picture = items.find(item => item.kind === "avatar" && !item.message && item.asset);
  const avatar = picture && !avatarFailed && asSlide(picture, current.origin);
  const slides = entries.flatMap(entry => {
    const item = items.find(i => i.kind !== "avatar" && i.message === entry.message_id);
    return item ? [asSlide(item, entry.origin)] : [];
  });
  const channels = items.filter(i => i.kind === "avatar" && i.message && i.name).map(i => asSlide(i, current.origin));
  const gallery: Gallery = { slides, channels, open: (selected, button) =>
    setView({ slides: slides.filter(s => s.asset), selected, button }) };
  function close() {
    const opener = view?.button;
    setView(undefined);
    requestAnimationFrame(() => opener?.focus());
  }
  return <div className="telegram-phone">
    <div hidden={!!view}>
    <div className="chat-bar">
      <a href={current.origin} aria-label="Перейти к публикации в Telegram" {...external}>
        <svg width="34" height="34" viewBox="0 0 32 32" aria-hidden="true">
          <circle fill="#239edb" cx="16" cy="16" r="16"/>
          <path fill="white" d="M6 15.3Q5 16 6.4 16.6L11 18l10.4-6.6q.8-.5.2.3L13.7 19l6.4 4.6q1.5 1 1.9-.9l2.6-13.4q.3-1.7-1.6-1Z"/>
        </svg>
      </a>
      <div><strong dir="auto">{name}</strong><small>{chat?.topic ? "Telegram · Тема № " + chat.topic : "Пост в Telegram"}</small></div>
      {avatar ? <button type="button" className="chat-avatar" aria-label={"Аватар · " + name}
        onClick={e => setView({ slides: [avatar], selected: avatar, button: e.currentTarget })}>
        <img src={avatar.url} alt="" onError={() => setAvatarFailed(true)} />
      </button> : <span aria-hidden="true">{initials}</span>}
    </div>
    <div className="chat-messages" tabIndex={0} role="region" aria-label="Сообщения публикации">
      <Publication post={current} gallery={gallery} />
      {repeat && <><h3>Новый повтор</h3><Publication post={repeat} gallery={gallery} /></>}
      {manifest.state === "loading" && <span className="chat-day" role="status">Загрузка медиа…</span>}
      {manifest.state === "error" && <button className="chat-retry" type="button" onClick={manifest.retry}>Загрузить медиа ещё раз</button>}
    </div>
    <a className="chat-open" href={current.origin} {...external}>Открыть в Telegram
      <svg width="17" height="17" viewBox="0 0 20 20" aria-hidden="true">
        <path d="M4 16 16 4M5 4h11v11" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="2"/>
      </svg>
    </a>
    </div>
    {view && <Viewer {...view} close={close} />}
  </div>;
}
