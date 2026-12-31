import { useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { locationFor, useNavigation } from "./navigation";
import { Notice } from "./state";

export type Filters = { q: string; project: string; state: string; kind: string };
type Base = { title: string; anchor: number; count: number; date: string };
type Post = Base & { source: string; origin: string };
type Check = Post & { project_id: string; progress: "selected" | "checking" | "finalizing"; kind: string };
export type Ticket = Base & { lane: string; id: string; project_id: string; kind: string; state: string };
export type BoardData = {
  projects: Record<string, string>; counts: Record<string, number>; prospective_counts?: Record<string, number>; states: string[];
  items: Ticket[]; incoming: number; pending: Post[]; processing: Post[]; checks: Check[];
};
type Props = {
  data: BoardData; filters: Filters; statuses: Record<string, string>; children: ReactNode;
  stage: string; move: (stage: string) => void; open: (card: Ticket, state?: string) => void;
  page: number; setPage: (n: number) => void; panel: string; show: (key: string) => void;
};

const lanes: Record<string, string> = {
  checking: "Проверка", open: "На ревью", prospective: "Перспективные идеи", accepted: "В работе", deferred: "Отложено", implemented: "Готово",
};
const progress = { selected: "Проект выбран", checking: "Идёт проверка", finalizing: "Подготовка вывода" };
const symbols: Record<string, string> = {
  checking: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  prospective: "M9 18h6m-5 3h4M9 15c0-3-4-3-4-7a7 7 0 0 1 14 0c0 4-4 4-4 7Z",
  open: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v6m0 3v1",
  accepted: "M12 3a9 9 0 1 1 0 18 9 9 0 1 1 0-18M12 7v10a5 5 0 0 0 0-10",
  deferred: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l4 2",
  implemented: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6",
  plane: "M2 11L22 3l-4 18-7-5-3 2v-5l9-6-7 8",
  flow: "M3 12h5l2 3h4l2-3h5M3 12l3-8h12l3 8v7H3z", list: "M4 6h16M4 12h16M4 18h16",
  filters: "M3 7h4m4 0h10M3 17h10m4 0h4M7 5h4v4H7zM13 15h4v4h-4z",
};
function Icon({ name }: { name: string }) {
  return <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d={symbols[name]} /></svg>;
}

export function Sheet({ label, close, children, extra, reader }: {
  reader?: boolean;
  label: string; close: () => void; children: ReactNode; extra?: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const panel = dialog.current!;
    panel.showModal();
    return () => panel.close();
  }, []);
  return <dialog aria-label={label} ref={dialog} className={reader ? "research-sheet reading-ticket" : "research-sheet"} onCancel={e => { e.preventDefault(); close(); }}>
    <div className="sheet-top">
      <button className="bare" onClick={close}>← К исследованиям</button>{extra}
      <button className="button secondary" aria-label="Закрыть" onClick={close}>×</button>
    </div>
    {children}
  </dialog>;
}

function Stamp({ item }: { item: Base }) {
  return <small><Icon name="plane" />№ {item.anchor} · {new Date(item.date).toLocaleDateString("ru", { day: "numeric", month: "short" })}</small>;
}

function Stream({ data, page, setPage }: Pick<Props, "data" | "page" | "setPage">) {
  const row = (post: Post) => <a key={post.source + post.anchor} className="research-ticket"
    href={post.origin} target="_blank" rel="noreferrer">{post.title}<Stamp item={post} />
    {post.count > 1 && <small>Сообщений {post.count}</small>}</a>;
  return <div className="research-flow">
    <h2>Общий поток</h2>
    {data.states.includes("review") && <Notice>Очередь ждёт оценки предыдущего разбора. Новые посты остаются во входящих.</Notice>}
    <h3>В обработке · {data.processing.length}</h3>
    {data.processing.map(row)}
    <h3>Поступило · {data.incoming}</h3>
    {data.pending.map(row)}
    {!data.incoming && <p>Нет постов в ожидании.</p>}
    <div className="research-controls">
      {page > 1 && <button className="button" onClick={() => setPage(page - 1)}>Назад</button>}
      {page * 30 < data.incoming && <button className="button" onClick={() => setPage(page + 1)}>Далее</button>}
    </div>
  </div>;
}

function projectOrder(data: BoardData): string[] {
  return Object.keys(data.projects).sort((a, b) => (data.counts[b] || 0) - (data.counts[a] || 0)
    || (data.prospective_counts?.[b] || 0) - (data.prospective_counts?.[a] || 0)
    || data.projects[a].localeCompare(data.projects[b], "ru"));
}

function ProjectBadges({ review, prospective }: { review: number; prospective: number }) {
  if (!review && !prospective) return null;
  return <span className="project-badges" aria-hidden="true">
    {review > 0 && <b className="project-badge review" title={"На ревью: " + review}><Icon name="open" />{review}</b>}
    {prospective > 0 && <b className="project-badge prospective" title={"Перспективные идеи: " + prospective}><Icon name="prospective" />{prospective}</b>}
  </span>;
}

function ProjectTabs({ data, project, change }: { data: BoardData; project: string; change: (id: string) => void }) {
  const list = projectOrder(data);
  const rail = useRef<HTMLDivElement>(null);
  const keyboard = useRef(false);
  useLayoutEffect(() => {
    const nav = rail.current;
    if (!nav) return;
    const button = nav.querySelector<HTMLButtonElement>("[aria-selected=true]");
    if (!button) return;
    if (keyboard.current) { button.focus({ preventScroll: true }); keyboard.current = false; }
    nav.scrollLeft = button.offsetLeft - (nav.clientWidth - button.offsetWidth) / 2;
  }, [project, list.join("/")]);
  if (!list.length) return null;
  return <div className="project-rail">
    <div className="project-tabs" role="tablist" ref={rail} aria-label="Проекты" onKeyDown={event => {
      const i = list.indexOf(project);
      const j = ({ ArrowLeft: i-1, ArrowRight: i+1, Home: 0, End: list.length-1 } as Record<string, number>)[event.key];
      if (j === undefined) return;
      event.preventDefault();
      const next = list[(j + list.length) % list.length];
      if (next !== project) { keyboard.current = true; change(next); }
    }}>
      {list.map(key => <button key={key} role="tab" aria-selected={key === project} id={"board-" + key}
        aria-label={data.projects[key] + ", на ревью " + (data.counts[key] || 0) + ", перспективных идей " + (data.prospective_counts?.[key] || 0)} aria-controls="project-board"
        tabIndex={key === project ? 0 : -1} onClick={() => change(key)}>
        {data.projects[key]}<ProjectBadges review={data.counts[key] || 0} prospective={data.prospective_counts?.[key] || 0} />
      </button>)}
    </div>
    <label className="all-projects"><Icon name="list" /><span>Все проекты</span>
      <select aria-label="Все проекты" value={project} onChange={e => change(e.target.value)}>
        {list.map(id => <option key={id} value={id}>{data.projects[id]}{data.counts[id] ? " · ревью " + data.counts[id] : ""}
          {data.prospective_counts?.[id] ? " · идеи " + data.prospective_counts[id] : ""}</option>)}
      </select>
    </label>
  </div>;
}

function Tickets({ items, statuses, open, drag, archive = false }: {
  items: Ticket[]; statuses: Props["statuses"]; open: Props["open"]; drag: (item: Ticket | null) => void; archive?: boolean;
}) {
  const [limit, more] = useState(30);
  return <>{items.slice(0, limit).map(item => <button key={item.id} id={"research-" + item.id}
    className="research-ticket item" onClick={() => open(item)} draggable={!archive || item.state === "declined"}
    onDragStart={e => { drag(item); e.dataTransfer.setData("text/plain", item.title); }} onDragEnd={() => drag(null)}>
    <span>{item.title}</span><Stamp item={item} />
    {item.lane === "prospective" && <small>Польза требует проверки</small>}
    {item.state === "uncertain" && item.lane === "open" && <small>Есть возражения</small>}
    {archive && <small>{statuses[item.state]}</small>}
    {item.kind === "unexpected" && <small>Неожиданное применение</small>}
    {item.count > 1 && <small>Материалов {item.count}</small>}
  </button>)}
  {items.length > limit && <button className="button secondary" onClick={() => more(n => n+30)}>Ещё · {items.length-limit}</button>}</>;
}

export function InvestigationBoard({ data, filters, statuses, stage, move, open, page, setPage, panel, show, children }: Props) {
  const { go } = useNavigation();
  const [over, hover] = useState("");
  const dragged = useRef<Ticket | null>(null);
  const query = useRef<HTMLInputElement>(null);
  const filtered = filters.q || filters.kind || filters.state;
  const ids = projectOrder(data);
  const matches = new Set(data.items.map(t => t.project_id));
  const project = filters.project || ids.find(id => !filtered || matches.has(id)) || ids[0] || "";
  const visible = data.items.filter(t => t.project_id === project);
  const checking = data.checks.filter(t => t.project_id === project && !filters.state
    && (!filters.kind || t.kind === filters.kind) && (!filters.q || t.title.toLowerCase().includes(filters.q.toLowerCase())
    || filters.q === "№" + t.anchor));
  const archive = visible.filter(item => !(item.lane in lanes));
  const grouped = Object.entries(lanes).map(([key, name]) => {
    const items = visible.filter(item => item.lane === key);
    return { key, name, items, count: key === "checking" ? checking.length : items.length };
  });
  const nonempty = grouped.filter(g => g.count);
  const view = nonempty.some(g => g.key === stage) ? stage : nonempty[0]?.key || "open";
  const selected = stage.startsWith("show:") ? stage.slice(5) : view;
  const change = (id: string) => {
    move("open");
    go(locationFor("research", { ...filters, project: id }));
  };
  function search(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    show(""); move("open");
    go(locationFor("research", { project, q: query.current?.value.trim(),
      state: String(form.get("state") ?? filters.state), kind: String(form.get("kind") ?? filters.kind) }));
  }
  function drag(item: Ticket | null) {
    dragged.current = item;
    if (!item) hover("");
  }
  const ticketProps = { statuses, open, drag };
  const close = () => show("");
  return <>
    <ProjectTabs data={data} project={project} change={change} />
    <div role={project ? "tabpanel" : undefined} aria-labelledby={data.projects[project] ? "board-" + project : undefined} id="project-board">
      <div className="board-tools">
        <button className="bare" onClick={() => { setPage(1); show("flow"); }}>
          <Icon name="flow" />Общий поток · Поступило {data.incoming} · Подбор {data.processing.length} ›
        </button>
        <form className="board-search" onSubmit={search}>
          <input type="search" ref={query} aria-label="Поиск в исследованиях" maxLength={160} placeholder="Тема, №81" defaultValue={filters.q} />
          <button className="button secondary" aria-label="Найти"><Icon name="checking" /></button>
          <button type="button" className="button secondary" onClick={() => show("filter")}><Icon name="filters" />Фильтры</button>
        </form>
      </div>
      {filtered && <p className="filter-note">В проекте · {[filters.q, statuses[filters.state],
        filters.kind && (filters.kind === "direct" ? "Прямое" : "Неожиданное")].filter(Boolean).join(" · ")}
        <button className="bare" onClick={() => go(locationFor("research", { project }))}>Сбросить фильтры</button></p>}
      {children}
      {!visible.length && !checking.length ? <p className="board-empty">{filtered ? "Совпадений нет." :
        "Исследований пока нет. Здесь появятся результаты проверки проектов."}</p> :
        <>
          <label className="board-stage">Этап
            <select value={selected} onChange={e => move("show:" + e.target.value)}>
              {grouped.map(g => <option value={g.key} key={g.key}>{g.name} · {g.count}</option>)}
            </select>
          </label>
          <div className="board-columns">
            {grouped.map(({ key, name, items, count }) => <section key={key} data-lane={key} aria-label={name}
              className={"board-lane" + (key === selected ? " current" : "") + (key === over ? " over" : "")}
              onDragOver={e => {
                if (dragged.current && dragged.current.lane !== key && key !== "checking" && key !== "prospective") {
                  e.preventDefault(); hover(key);
                }
              }} onDragLeave={() => hover("")} onDrop={e => {
                e.preventDefault();
                const item = dragged.current;
                if (item && item.lane !== key && key !== "checking" && key !== "prospective") { open(item, key); }
                drag(null);
              }}>
              <h2><Icon name={key} />{name}<small>{count}</small></h2>
              {!count && <p className="lane-empty">Нет карточек</p>}
              {key === "checking" && checking.map(c => <a className="research-ticket" key={c.source + c.anchor}
                href={c.origin} target="_blank" rel="noreferrer">{c.title}<Stamp item={c} /><small>{progress[c.progress]}</small></a>)}
              <Tickets {...ticketProps} key={project} items={items} />
            </section>)}
          </div>
          {!!archive.length && <details className="research-history board-archive" key={project}
            open={!nonempty.length || !!filters.state && !(filters.state in lanes) || stage === "declined"}>
            <summary>Закрытые без внедрения · {archive.length}</summary>
            <Tickets {...ticketProps} items={archive} archive />
          </details>}
        </>}
    </div>
    {panel === "filter" && <Sheet label="Фильтры" close={close}>
      <form className="form" onSubmit={search}>
        <h2>Фильтры</h2>
        <label>Решение<select name="state" defaultValue={filters.state}><option value="">Все решения</option>
          {Object.entries(statuses).map(([k,v]) => <option key={k} value={k}>{v}</option>)}
        </select></label>
        <label>Применение<select name="kind" defaultValue={filters.kind}>
          <option value="">Любое</option><option value="direct">Прямое</option><option value="unexpected">Неожиданное</option>
        </select></label>
        <button className="button primary">Применить</button>
      </form>
    </Sheet>}
    {panel === "flow" && <Sheet label="Общий поток" close={close}>
      <Stream data={data} page={page} setPage={setPage} />
    </Sheet>}
  </>;
}
