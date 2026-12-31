import { useState } from "react";
import type { FormEvent } from "react";
import type { Project } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

type Candidate = {
  id: string; name: string; description?: string; folder?: string; project?: string;
  state: "active" | "excluded" | "draft" | "new";
};
const labels = { active: "Уже добавлен", excluded: "Убран ранее", draft: "Черновик", new: "Доступен" };
const home = locationFor("projects");
const href = (id: string) => locationFor("projects", { id });

function projectStatus(project: Project) {
  if (project.archived_at) return "В архиве";
  if (project.draft_dirty || !project.confirmed_revision) return "Черновик";
  return "Паспорт подтверждён";
}

function Finder({ value, set }: { value: string; set: (value: string) => void }) {
  return <label className="project-finder">Поиск по названию
    <input type="search" value={value} onChange={e => set(e.target.value)} />
  </label>;
}

function Picker() {
  const catalog = useLoad<{items: Candidate[]}>("/projects/codex");
  const [selected, select] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [sending, busy] = useState(false);
  const [failed, setFailed] = useState(false);
  const { go } = useNavigation();
  const mutate = useMutation();
  const rows = catalog.state === "ready" ? catalog.data.items.filter(item =>
    item.name.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())).sort((a,b) =>
    Number(a.state === "active") - Number(b.state === "active") || a.name.localeCompare(b.name, "ru")) : [];
  const apply = async () => {
    if (sending || !selected.length) return;
    busy(true);
    setFailed(false);
    try {
      await mutate("/projects/codex", {ids: selected});
      go(home);
    } catch { setFailed(true); }
    finally { busy(false); }
  };
  return <>
    <Page title="Проекты Codex" action={<Link href={home}>Отмена</Link>} />
    <p className="project-hint">Отметьте проекты для добавления. Убранные вернутся только по вашему выбору.</p>
    <div className="project-tools">
      <Finder value={query} set={setQuery} />
      <Link href={href("new")}>Создать вручную</Link>
    </div>
    {catalog.state === "loading" && <Notice>Загружаем проекты Codex…</Notice>}
    {catalog.state === "error" && <RequestFailure subject="Каталог Codex недоступен"
      error={catalog.error} retry={catalog.retry} />}
    {catalog.state === "ready" && <section data-page-ready aria-label="Выбор проектов">
      {rows.length ? <div className="project-grid">{rows.map(item =>
        <label key={item.id} className={item.state === "active" ? "included" : ""}>
          <input type="checkbox" checked={selected.includes(item.id) || item.state === "active"}
            disabled={item.state === "active" || sending} onChange={e => {
              const add = e.currentTarget.checked;
              select(list => add ? [...list,item.id] : list.filter(id => id !== item.id));
            }} />
          <span><strong>{item.name}</strong>
            <small>{labels[item.state]}{item.folder && item.name !== item.folder && " · " + item.folder}</small>
            {item.description && <span className="project-goal">{item.description}</span>}
          </span>
        </label>)}</div> : <div className="state-box"><h2>Проекты не найдены</h2>
          {query ? <button className="button secondary" onClick={() => setQuery("")}>Сбросить поиск</button>
            : <p>Создайте проект в Codex или добавьте его вручную.</p>}</div>}
      <footer className="project-save">
        {failed && <Notice>Не удалось добавить проекты. Повторите попытку или <button className="bare"
          onClick={() => { select([]); setFailed(false); catalog.retry(); }}>обновите каталог и выберите заново</button>.</Notice>}
        <strong role="status">Выбрано · {selected.length}</strong>
        <button className="button primary" disabled={!selected.length || sending} onClick={() => void apply()}>
          {sending ? "Добавляем…" : "Добавить выбранные"}</button>
      </footer>
    </section>}
  </>;
}

function Directory({ projects, refresh }: { projects: Project[]; refresh: () => void }) {
  const [query, setQuery] = useState("");
  const [removed, toggle] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState(false);
  const mutate = useMutation();
  const active = projects.filter(p => !p.archived_at);
  const count = active.filter(p => p.confirmed_revision).length;
  const filtered = projects.filter(p => Boolean(p.archived_at) === removed &&
    p.name.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
    .sort((a,b) => Number(!!b.confirmed_revision) - Number(!!a.confirmed_revision));
  const change = async (p: Project) => {
    setBusy(true);
    fail(false);
    try {
      await mutate("/projects/" + p.id + (p.archived_at ? "/restore" : "/archive"));
      refresh();
    } catch { fail(true); }
    finally { setBusy(false); }
  };
  return <>
    <Page title="Проекты" action={<Link className="link-button primary" href={href("codex")}>Добавить проект</Link>} />
    <p className="project-hint">Новые проекты Codex добавляются автоматически. «Убрать» исключает проект из исследований и сохраняет его историю.</p>
    <section className="project-directory" data-page-ready>
      <div className="project-tools">
        <div className="portfolio-switch">
          <button aria-pressed={!removed} onClick={() => toggle(false)}>В списке · {active.length}</button>
          <button aria-pressed={removed} onClick={() => toggle(true)}>Убраны · {projects.length-active.length}</button>
        </div>
        <Finder value={query} set={setQuery} />
      </div>
      {!removed && <p className="meta">В исследованиях · {count}　 Черновики · {active.length-count}</p>}
      {error && <Notice>Список не изменился. Попробуйте ещё раз.</Notice>}
      {filtered.length ? <ul className="project-list">{filtered.map(p =>
        <li key={p.id}>
          <div><Link className="project-name" id={"project-"+p.id} href={href(p.id)}>{p.name}</Link>
            <span className="project-goal">{p.goal || p.question}</span></div>
          <span className="project-state">{removed ? "Убран" : !p.confirmed_revision ? "Черновик" :
            p.draft_dirty ? "В исследованиях · есть правки" : "В исследованиях"}</span>
          <div className="actions">
            {!removed && <Link className="link-button secondary" aria-label={"Изменить " + p.name} href={href(p.id)}>Изменить</Link>}
            <button className="button secondary" disabled={busy} onClick={() => void change(p)}
              aria-label={(removed ? "Вернуть " : "Убрать ") + p.name}>{removed ? "Вернуть" : "Убрать"}</button>
          </div>
        </li>)}</ul> : <div className="state-box"><h2>{query ? "Проекты не найдены" :
          removed ? "Убранных проектов нет" : "Добавьте проект"}</h2>
          {query && <button className="button secondary" onClick={() => setQuery("")}>Сбросить поиск</button>}</div>}
    </section>
  </>;
}

export function Projects({ projectId }: { projectId: string }) {
  if (projectId === "codex") return <Picker />;
  return <ProjectPage projectId={projectId} />;
}

function ProjectPage({ projectId }: { projectId: string }) {
  const result = useLoad<Project[]>("/projects", true);
  if (result.state === "loading") return <><Page title="Проекты" /><Notice>Загружаем проекты…</Notice></>;
  if (result.state === "error") return <><Page title="Проекты" />
    <RequestFailure subject="Проекты не загрузились" error={result.error} retry={result.retry} /></>;
  if (!projectId) return <Directory projects={result.data} refresh={result.retry} />;
  const active = result.data.find(entry => entry.id === projectId);
  return <>
    <Page title={projectId === "new" ? "Новый проект" : "Проекты"} action={<Link href={home}>К проектам</Link>} />
    <section className="stack" data-page-ready>
      {!active && projectId !== "new" ? <h2>Проект недоступен</h2> :
        <ProjectForm project={active} refresh={result.retry} />}
    </section>
  </>;
}

function ProjectForm({ project, refresh }: { project?: Project; refresh: () => void }) {
  const { go } = useNavigation();
  const mutate = useMutation();
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const confirmed = Boolean(project?.confirmed_revision && !project.draft_dirty);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (sending) return;
    const form = new FormData(event.currentTarget);
    const values = {
      name: form.get("name"), goal: form.get("goal"), question: form.get("question"),
      constraints: String(form.get("constraints") ?? "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    };
    setSending(true);
    setError(null);
    try {
      const saved = await mutate<Project>(project ? `/projects/${project.id}` : "/projects",
        values, project ? "PUT" : "POST");
      if (!confirmed) await mutate(`/projects/${saved.id}/confirm`);
      if (project) refresh();
      else go(locationFor("projects", { id: saved.id }));
    } catch { setError("Паспорт не удалось обновить. Проверьте поля и повторите."); }
    finally { setSending(false); }
  };
  const archive = async () => {
    if (!project || sending) return;
    setSending(true);
    setError(null);
    try { await mutate(`/projects/${project.id}/archive`); go(home); }
    catch { setError("Архив не обновился. Попробуйте снова."); }
    finally { setSending(false); }
  };
  return <>
    <h2>{project ? project.name : "Добавьте проект"}</h2>
    {project && <p className="meta">{projectStatus(project)}</p>}
    {error && <Notice>{error}</Notice>}
    {project?.archived_at ? <>
      <p>История решений сохранена. Новые предложения для проекта остановлены.</p>
      <Link className="link-button secondary" href={locationFor("journal")}>К решениям</Link>
    </> : <>
      <form className="form" onSubmit={(event) => void submit(event)}>
        <label>Название<input name="name" defaultValue={project?.name} maxLength={160} required /></label>
        <div className="field"><label htmlFor="goal">Цель</label>
          <textarea id="goal" name="goal" defaultValue={project?.goal ?? ""} maxLength={2000} required /></div>
        <div className="field"><label htmlFor="question">Вопрос</label>
          <textarea id="question" name="question" defaultValue={project?.question} maxLength={2000} required /></div>
        <div className="field"><label htmlFor="constraints">Ограничения</label>
          <textarea id="constraints" name="constraints" defaultValue={project?.constraints.join("\n")} /></div>
        <div className="actions">
          <button className="button primary" disabled={sending}>
            {sending ? "Сохраняем…" : confirmed ? "Сохранить черновик" : "Подтвердить вопрос"}
          </button>
          {confirmed && <button className="button secondary" type="button" onClick={() => setConfirmArchive(true)}>
            Архивировать проект
          </button>}
        </div>
      </form>
      {confirmArchive && <Notice action={<div className="actions">
        <button className="button primary" disabled={sending} onClick={() => void archive()}>Перевести в архив</button>
        <button className="button secondary" onClick={() => setConfirmArchive(false)}>Отмена</button>
      </div>}>Перевести проект в архив? Новые предложения остановятся.</Notice>}
    </>}

  </>;
}
