import { expect, test } from "@playwright/test";

const title = "Проверка резервной копии на медленной сети";
const quote = "В синтетическом журнале подтверждено повторное подключение.";

test("previews an adjustment, reconciles both lost outcomes, and undoes it from history", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=today");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Сегодня" })).toBeVisible();
  const session = await page.request.get("/session");
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const draft = await page.request.post("/projects", {
    headers, data: { name: "Учебная проверка восстановления", question: "Что происходит на медленной сети?" },
  });
  expect(draft.status()).toBe(201);
  const { id: project } = await draft.json();
  expect((await page.request.post(`/projects/${project}/confirm`, { headers })).status()).toBe(201);
  const capture = await page.request.post("/inbox/captures", {
    headers, data: { request_id: crypto.randomUUID(), title, origin: "https://example.test/feedback-evidence", note: quote, project_id: project },
  });
  expect(capture.status()).toBe(201);
  const idea = await page.request.post("/testing/proposals", { headers, data: {
    capture_id: (await capture.json()).capture_id, project_id: project, title,
    summary: "Проверка восстановления на синтетических данных.", next_step: "Сравнить время двух восстановлений.",
  } });
  expect(idea.status()).toBe(201);

  await page.goto(`/?view=today&project=${project}`);
  await page.getByRole("link", { name: new RegExp(title) }).press("Enter");
  const open = page.getByRole("button", { name: "Уточнить обзор" });
  await open.press("Enter");
  await expect(page.getByRole("heading", { name: "Почему находка сейчас не нужна" })).toBeFocused();
  const date = page.getByLabel("Не раньше даты");
  await page.getByRole("radio", { name: "Позже" }).check();
  await date.fill("2027-01-15");
  const preview = page.getByRole("button", { name: "Посмотреть изменения" });
  await preview.click();
  await expect(page.getByRole("heading", { name: "Проверьте изменение" })).toBeFocused();
  await expect(page.getByText("Карточка вернётся при новом основании с 15.01.2027.")).toBeVisible();
  for (const width of [320, 390, 768, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate((large) => { document.documentElement.style.fontSize = large ? "200%" : ""; }, width <= 390);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
  await page.keyboard.press("Escape");
  await expect(date).toHaveValue("2027-01-15");
  await page.getByRole("button", { name: "Отмена", exact: true }).press("Enter");
  await expect(open).toBeFocused();

  await open.press("Enter");
  await preview.click();
  const confirm = page.getByRole("button", { name: "Подтвердить изменение" });
  let actionId: string | undefined;
  await page.route("**/brief/feedback", async (route) => {
    actionId = route.request().postDataJSON().id as string;
    await route.abort("connectionreset");
  }, { times: 1 });
  await confirm.click();
  await expect(page.getByText("Сохранение не подтверждено.")).toBeVisible();
  await page.getByRole("button", { name: "Проверить состояние" }).click();
  await expect(page.getByText("Квитанция пока не найдена.")).toBeVisible();
  let committed = 0;
  await page.route("**/brief/feedback", async (route) => {
    expect(route.request().postDataJSON().id).toBe(actionId);
    committed = (await route.fetch()).status();
    await route.abort("connectionreset");
  }, { times: 1 });
  await page.getByRole("button", { name: "Повторить подтверждение" }).click();
  await expect(page.getByText("Сохранение не подтверждено.")).toBeVisible();
  expect(committed).toBe(201);
  await page.getByRole("button", { name: "Проверить состояние" }).click();
  await expect(page.getByRole("heading", { name: "Уточнение сохранено" })).toBeFocused();
  await expect(page.getByRole("link", { name: new RegExp(title) })).toHaveCount(0);

  await page.getByText("На чём основано", { exact: false }).click();
  const evidence = page.getByRole("link", { name: "example.test", exact: true });
  const exact = new URL((await evidence.getAttribute("href"))!, page.url());
  expect(exact.searchParams.get("version")).toBe("1");
  await evidence.press("Enter");
  await expect(page.getByText(quote)).toBeVisible();
  await page.getByRole("link", { name: "К основанию карточки" }).click();
  await expect(evidence).toBeFocused();

  const history = page.getByRole("link", { name: "История обратной связи" });
  await history.press("Enter");
  const entry = page.getByRole("listitem").filter({ hasText: title });
  await entry.getByRole("button", { name: "Отменить действие" }).click();
  await expect(page.getByRole("status")).toHaveText("Действие отменено.");
  await expect(entry.getByText(/Отменено/)).toBeVisible();
  await page.getByRole("link", { name: "К обзору", exact: true }).click();
  await expect(history).toBeFocused();
  await expect(page.getByRole("link", { name: new RegExp(title) })).toBeVisible();
});
