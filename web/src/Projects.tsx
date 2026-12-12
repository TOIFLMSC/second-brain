import { useState } from "react";
import type { FormEvent } from "react";
import type { Project } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

function projectStatus(project: Project) {
  if (project.archived_at) return "В архиве";
  if (project.draft_dirty || !project.confirmed_revision) return "Черновик";
  return "Паспорт подтверждён";
}

export function Projects({ projectId }: { projectId: string }) {
  const result = useLoad<Project[]>("/projects");
  if (result.state === "loading") return <><Page title="Проекты" /><Notice>Загружаем проекты…</Notice></>;
  if (result.state === "error") return <><Page title="Проекты" />
    <RequestFailure subject="Проекты не загрузились" error={result.error} retry={result.retry} /></>;
  const active = result.data.find((entry) => entry.id === projectId);
  if (projectId && projectId !== "new" && !active) return <>
    <Page title="Проекты" />
    <section className="state-box" data-page-ready>
      <h2>Проект недоступен</h2>
      <Link href={locationFor("projects")}>К проектам</Link>
    </section>
  </>;
  return <>
    <Page title="Проекты" action={result.data.length > 0 && !projectId
      ? <Link className="link-button primary" href={locationFor("projects", { id: "new" })}>Добавить проект</Link>
      : undefined} />
    <section className="stack" data-page-ready>
      {!projectId && result.data.length > 0
        ? <ul className="ledger">
          {result.data.map((project) => <li key={project.id}>
            <Link id={`project-${project.id}`} className="record-link"
              href={locationFor("projects", { id: project.id })}>{project.name}</Link>
            <p className="meta">{projectStatus(project)}</p>
            <p>{project.goal}</p>
          </li>)}
        </ul>
        : <ProjectForm project={active} refresh={result.retry} />}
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
    try { await mutate(`/projects/${project.id}/archive`); refresh(); }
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
    {project && <Link href={locationFor("projects")}>К проектам</Link>}
  </>;
}
