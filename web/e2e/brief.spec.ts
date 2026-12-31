import { expect, test } from "@playwright/test";

const projectName = "Учебный архив напоминаний";
const title = "Восстановление напоминаний после отключения сети";
const quotation = "Экспорт синтетического календаря содержит исключения.";
const address = "https://example.test/brief-evidence";

test("opens an exact brief source and restores the day and project", async ({ page, context }) => {
  await page.goto("/");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Входящие" })).toBeVisible();

  const session = await page.request.get("/session");
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const draft = await page.request.post("/projects", {
    headers, data: { name: projectName, question: "Сохраняются ли исключения при восстановлении?" },
  });
  expect(draft.status()).toBe(201);
  const { id: project } = await draft.json();
  expect((await page.request.post("/projects/" + project + "/confirm", { headers })).status()).toBe(201);
  const capture = await page.request.post("/inbox/captures", {
    headers, data: { request_id: crypto.randomUUID(), title, origin: address, note: quotation, project_id: project },
  });
  expect(capture.status()).toBe(201);
  const idea = await page.request.post("/testing/proposals", {
    headers, data: {
      capture_id: (await capture.json()).capture_id, project_id: project, title,
      summary: "Можно восстановить модель расписания.", next_step: "Сравнить расписание до и после импорта.",
    },
  });
  expect(idea.status()).toBe(201);

  await page.getByRole("link", { name: "Сегодня", exact: true }).click();
  await expect(page.getByText("Покрытие дня не подтверждено", { exact: false })).toBeVisible();
  await page.getByLabel("Проект", { exact: true }).selectOption(project);
  const day = await page.getByLabel("День обзора").inputValue();
  const event = page.getByRole("link", { name: new RegExp(title) });
  await expect(event).toBeVisible();
  await event.press("Enter");
  await expect(page.getByRole("heading", { name: title })).toBeFocused();
  await page.getByText("На чём основано", { exact: false }).click();
  const evidence = page.getByRole("link", { name: "example.test", exact: true });
  const href = (await evidence.getAttribute("href"))!;
  const route = new URL(href, page.url());
  expect(route.searchParams.get("project")).toBe(project);
  expect(route.searchParams.get("day")).toBe(day);
  expect(route.searchParams.get("source")).toBeTruthy();
  expect(route.searchParams.get("revision")).toBeTruthy();

  await evidence.press("Enter");
  await expect(page.getByText(quotation)).toBeVisible();
  await expect(page.getByRole("heading", { name: "example.test" })).toBeFocused();
  await expect(page.getByRole("link", { name: "Первоисточник" })).toHaveAttribute("href", address);
  await page.getByRole("link", { name: "К основанию карточки" }).click();
  await expect(evidence).toBeFocused();
  await expect(page.getByLabel("Проект", { exact: true })).toHaveValue(project);

  const direct = await context.newPage();
  await direct.setViewportSize({ width: 1280, height: 900 });
  await direct.goto(route.href);
  await expect(direct.getByText(quotation)).toBeVisible();
  await direct.getByRole("link", { name: "К основанию карточки" }).click();
  await expect(direct.getByRole("link", { name: "example.test", exact: true })).toBeFocused();
  await expect(direct.getByRole("region", { name: "Находки дня" })).toBeVisible();
  await direct.setViewportSize({ width: 768, height: 900 });
  expect(await direct.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(768);
  await direct.getByRole("link", { name: "Открыть предложение" }).click();
  await expect(direct.getByRole("heading", { name: title })).toBeVisible();
  await direct.getByRole("link", { name: "К обзору" }).click();
  await expect(direct.getByLabel("Проект", { exact: true })).toHaveValue(project);

  const cachedEvidence = direct.getByRole("link", { name: "example.test", exact: true });
  await expect(cachedEvidence).toBeVisible();
  expect((await direct.request.post("/projects/" + project + "/archive", { headers })).status()).toBe(200);
  await cachedEvidence.click();
  await expect(direct.getByRole("heading", { name: "Основание недоступно" })).toBeVisible();
  await expect(direct.getByText(quotation)).toHaveCount(0);
});
