import { expect, test } from "@playwright/test";

const original = "Экспорт настроек редактора";
const separate = "Перенос заметок на другой диск";
const quote = "Вымышленная версия переносит заметки между папками.";

test("previews an exact event split, restores evidence focus, and undoes by receipt", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=today");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Сегодня" })).toBeVisible();
  const headers = { "X-CSRF-Token": (await (await page.request.get("/session")).json()).csrf_token };
  const draft = await page.request.post("/projects", {
    headers, data: { name: "Учебная группировка публикаций", question: "Что изменится при обновлении редактора?" },
  });
  expect(draft.status()).toBe(201);
  const { id: project } = await draft.json();
  expect((await page.request.post(`/projects/${project}/confirm`, { headers })).status()).toBe(201);
  const publish = async (title: string, origin: string, note: string) => {
    const material = await page.request.post("/inbox/captures", {
      headers, data: { request_id: crypto.randomUUID(), title, origin, note, project_id: project },
    });
    expect(material.status()).toBe(201);
    const result = await page.request.post("/testing/proposals", { headers, data: {
      capture_id: (await material.json()).capture_id, project_id: project, title,
      summary: "Описание вымышленного предложения.", next_step: "Сверить версию на учебном проекте.",
    } });
    expect(result.status()).toBe(201);
    return await result.json();
  };
  const main = await publish(original, "https://example.test/editor-backup", "Вымышленная версия сохраняет настройки в архиве.");
  const split = await publish(separate, "https://example.test/note-transfer", quote);
  expect((await page.request.post("/brief/links", { headers, data: {
    id: crypto.randomUUID(), anchor_source_id: main.source_id, anchor_revision_id: main.revision_id,
    member_source_id: split.source_id, member_revision_id: split.revision_id, relation: "republish",
  } })).status()).toBe(201);

  await page.goto(`/?view=today&project=${project}`);
  await page.getByRole("link", { name: new RegExp(original) }).press("Enter");
  const day = await page.getByLabel("День обзора").inputValue();
  await page.getByText("На чём основано", { exact: false }).click();
  const trigger = page.getByRole("link", { name: "Проверить группировку", exact: true });
  await trigger.press("Enter");
  await expect(page.getByRole("heading", { name: "Группировка события" })).toBeVisible();
  const choice = page.getByRole("radio", { name: new RegExp(separate) });
  const check = page.getByRole("button", { name: "Посмотреть состав" });
  await expect(check).toBeDisabled();
  await choice.check();
  await check.press("Enter");
  await expect(page.getByRole("heading", { name: "Проверить состав" })).toBeVisible();
  const comparison = page.locator(".grouping-comparison");
  await expect(comparison.locator("section").first()).toContainText(original);
  await expect(comparison.locator("section").last()).toContainText(separate);
  for (const width of [320, 390, 768, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate((large) => { document.documentElement.style.fontSize = large ? "200%" : ""; }, width <= 390);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
  const evidence = page.getByRole("link", { name: `Открыть редакцию · ${separate}`, exact: true });
  await evidence.press("Enter");
  await expect(page.getByText(quote)).toBeVisible();
  await page.goBack();
  await expect(evidence).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(choice).toBeChecked();
  await expect(choice).toBeFocused();
  await check.press("Enter");

  let committed = 0;
  await page.route("**/brief/grouping", async (route) => {
    committed = (await route.fetch()).status();
    await route.abort("connectionreset");
  }, { times: 1 });
  await page.getByRole("button", { name: "Разъединить", exact: true }).click();
  await expect(page.getByText("Сохранение не подтверждено.")).toBeVisible();
  expect(committed).toBe(201);
  await page.getByRole("button", { name: "Проверить состояние" }).click();
  await expect(page.getByRole("heading", { name: "Разъединение сохранено" })).toBeVisible();
  await page.getByRole("link", { name: "Открыть отдельное событие" }).click();
  await expect(page.getByText(separate, { exact: true })).toBeVisible();
  await expect(page.getByText(original, { exact: true })).toHaveCount(0);
  await page.goBack();
  await page.getByRole("link", { name: "История группировки" }).click();
  await page.getByRole("link", { name: "Квитанция 1", exact: true }).click();
  await page.getByRole("button", { name: "Отменить разъединение" }).click();
  await expect(page.getByRole("heading", { name: "Разъединение отменено" })).toBeVisible();
  await page.getByRole("link", { name: "К обзору", exact: true }).click();
  await expect(trigger).toBeFocused();
  await expect(page.getByLabel("День обзора")).toHaveValue(day);
  await expect(page.getByLabel("Проект", { exact: true })).toHaveValue(project);

  await trigger.press("Enter");
  await choice.check();
  await check.press("Enter");
  await expect(comparison.locator("section").last()).toContainText(separate);
  expect((await page.request.post("/brief/links", { headers, data: {
    id: crypto.randomUUID(), anchor_source_id: main.source_id, anchor_revision_id: main.revision_id,
    member_source_id: split.source_id, member_revision_id: split.revision_id, relation: "supports",
  } })).status()).toBe(201);
  await page.getByRole("button", { name: "Разъединить", exact: true }).click();
  await expect(page.getByText("Состав обновился. Выберите актуальную редакцию.")).toBeVisible();
  await expect(comparison).toHaveCount(0);
});
