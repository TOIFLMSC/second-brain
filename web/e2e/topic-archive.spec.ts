import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";

test("keeps the owner's correction through a polling failure and advances only after saving", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=sources");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Источники", exact: true })).toBeVisible();
  const { csrf_token } = await (await page.request.get("/session")).json();
  const response = await page.request.post("/sources/catalog/registrations", {
    headers: { "X-CSRF-Token": csrf_token },
    data: { request_id: randomUUID(), sources: [{ peer_id: "8529", peer_kind: "supergroup", username: null, topic_id: "22" }] },
  });
  expect(response.status(), await response.text()).toBe(201);
  const { source_ids: [sourceId] } = await response.json();
  let anchor = 45;
  let grouped = false;
  let failPoll = false;
  let reviewRequests = 0;
  const thread = randomUUID();
  let interrupted = false;
  await page.route(`**/telegram-topic-watch/${sourceId}`, async (route) => {
    if (failPoll) {
      await route.fulfill({ status: 503, json: { detail: "Offline" } });
      return;
    }
    await route.fulfill({ json: {
      state: "ready", analysis_state: interrupted ? "codex_interrupted" : "review",
      total: 4, done: anchor === 45 ? (grouped ? 3 : 1) : 4,
      current: {
        messages: grouped && anchor === 45 ? [45, 48, 51].map((message_id) => ({
          message_id, origin: `https://t.me/c/8529/22/${message_id}`,
          body: message_id === 45 ? "Текст учебного сообщения" : "",
          transcript: message_id === 48 ? "Формат выгрузки календаря" : null,
        })) : undefined,
        edition: 1, anchor_id: anchor, origin: `https://t.me/c/8529/22/${anchor}`, occurred_at: "2026-12-13T12:15:00Z",
        forwarded: anchor === 45, reply_origin: null, body: "Текст учебного сообщения",
        conclusion: "Проверить выгрузку календаря", reviewed: false, feedback: null,
        findings: grouped && anchor === 45 ? [{
          project_id: sourceId, project: "Календарь", title: "Повторный импорт", benefit: "Убрать дубли",
          check: "Выполнить дважды", uncertainty: "", citations: [], codex_thread_id: thread,
        }] : [],
      },
    } });
  });
  await page.route(`**/telegram-topic-watch/${sourceId}/45/review`, async (route) => {
    expect(route.request().postDataJSON()).toEqual({ edition: 1, feedback: "Приведи конкретный сценарий проверки" });
    reviewRequests++;
    if (reviewRequests === 1) {
      await route.abort("connectionreset");
      return;
    }
    anchor = 52;
    await route.fulfill({ json: { reviewed: true } });
  });
  await page.goto(`/?view=source&id=${sourceId}`);
  const archive = page.getByRole("region", { name: "Разбор архива" });
  await expect(archive.getByRole("heading", { name: "Сообщение 45" })).toBeVisible();
  grouped = true;
  await page.reload();
  await expect(archive.getByRole("heading", { name: "Группа из 3 сообщений" })).toBeVisible();
  await expect(archive.getByText(/Разобрано сообщений: 3 из 4/)).toBeVisible();
  await archive.getByText("Исходные сообщения", { exact: true }).press("Enter");
  const sources = archive.locator("details li");
  await expect(sources).toHaveCount(3);
  await expect(sources.nth(1).getByRole("link")).toHaveAttribute("href", "https://t.me/c/8529/22/48");
  await expect(sources.nth(1)).toContainText("Формат выгрузки календаря");
  await expect(sources.nth(2)).toContainText("Вложение без подписи");
  await expect(archive.locator("form")).toHaveCount(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const feedback = archive.getByLabel("Замечание к разбору");
  await feedback.fill("Приведи конкретный сценарий проверки");
  const codex = archive.getByRole("link", { name: "Продолжить в Codex · Календарь" });
  await expect(codex).toHaveAttribute("href", `codex://threads/${thread}`);
  await codex.evaluate((link) => link.addEventListener("click", (e) => {
    e.preventDefault();
    link.setAttribute("data-opened", "yes");
  }, { once: true }));
  await codex.press("Enter");
  await expect(codex).toHaveAttribute("data-opened", "yes");
  await expect(feedback).toHaveValue("Приведи конкретный сценарий проверки");
  expect(reviewRequests).toBe(0);
  failPoll = true;
  await expect(archive.getByText(/Свежий статус пока недоступен/)).toBeVisible({ timeout: 9500 });
  await expect(feedback).toHaveValue("Приведи конкретный сценарий проверки");
  failPoll = false;
  const submit = archive.getByRole("button", { name: "Сохранить оценку и продолжить" });
  await submit.click();
  await expect(archive.getByText(/Не удалось сохранить оценку/)).toBeVisible();
  await expect(feedback).toHaveValue("Приведи конкретный сценарий проверки");
  await submit.click();
  await expect(archive.getByRole("heading", { name: "Сообщение 52" })).toBeVisible();
  await expect(feedback).toHaveValue("");
  await expect(codex).toHaveCount(0);
  interrupted = true;
  await page.reload();
  await expect(archive.getByText(/Автоматический повтор остановлен/)).toBeVisible();
  expect(reviewRequests).toBe(2);
});
