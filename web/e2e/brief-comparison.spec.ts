import { expect, test } from "@playwright/test";

test("keeps the modes blind and reconciles a lost comparison rating", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Входящие" })).toBeVisible();
  const session = await page.request.get("/session");
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const project = await page.request.post("/projects", {
    headers, data: { name: "Учебный проект сравнения", question: "Восстанавливается ли курсор?" },
  });
  expect(project.status()).toBe(201);
  const { id: projectId } = await project.json();
  expect((await page.request.post(`/projects/${projectId}/confirm`, { headers })).status()).toBe(201);
  const capture = await page.request.post("/inbox/captures", { headers, data: {
    request_id: crypto.randomUUID(), project_id: projectId, title: "Учебная фиксация курсора",
    origin: "https://example.test/comparison-cursor", note: "Учебное основание о последнем курсоре.",
  } });
  expect(capture.status()).toBe(201);
  const proposal = await page.request.post("/testing/proposals", { headers, data: {
    capture_id: (await capture.json()).capture_id, project_id: projectId, title: "Сравнить позицию курсора",
    summary: "Проверить сдвиг на контрольной записи.", next_step: "Взять учебное наблюдение.",
  } });
  expect(proposal.status()).toBe(201);
  const idea = (await proposal.json()).idea_id;
  const seed = await page.request.post(`/testing/compare-fixture?idea=${idea}`, { headers });
  expect(seed.status()).toBe(200);
  const { day } = await seed.json();
  await page.goto(`/?view=today&day=${day}`);
  const opener = page.getByRole("link", { name: "Сравнить обзоры" });
  await opener.click();
  await expect(page.getByRole("heading", { name: "Сравнение обзоров" })).toBeVisible();
  await expect(page.getByText("обзор по вопросам проектов", { exact: false })).toHaveCount(0);
  for (const [width, fontSize] of [[320, 16], [390, 16], [736, 16], [1024, 16], [1440, 16], [320, 32], [390, 32]]) {
    await page.setViewportSize({ width, height: 840 });
    await page.evaluate((size) => { document.documentElement.style.fontSize = `${size}px`; }, fontSize);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  }
  await page.evaluate(() => { document.documentElement.style.removeProperty("font-size"); });
  const source = page.getByRole("button", { name: "Первичное основание" }).first();
  await source.click();
  await expect(page.getByRole("heading", { name: "Первичное основание" })).toBeFocused();
  await expect(page.getByRole("link", { name: "Первоисточник" })).toHaveAttribute("href", "https://example.test/comparison-cursor");
  await page.getByRole("button", { name: "К оценке" }).click();
  await expect(source).toBeFocused();
  await page.getByLabel("Ничья", { exact: true }).check();
  await page.getByRole("button", { name: "Сохранить оценку" }).click();
  await expect(page.getByText("Заполните оценки обоих вариантов", { exact: false })).toBeVisible();
  for (const select of await page.locator(".pilot-ratings select").all()) await select.selectOption("yes");
  await page.reload();
  await expect(page.getByText("Оценено 2 из 2 карточек")).toBeVisible();
  await page.route(`**/brief/comparisons/${day}/vote`, async (route) => {
    await route.fetch();
    await route.abort();
  }, { times: 1 });
  await page.getByRole("button", { name: "Сохранить оценку" }).click();
  await expect(page.getByText("Ответ не получен", { exact: false })).toBeVisible();
  await expect(page.getByLabel("Ничья", { exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "Сверить сохранение" }).click();
  await expect(page.getByRole("heading", { name: "Оценка сохранена" })).toBeFocused();
  await expect(page.getByText("Вариант А — обзор по вопросам проектов.")).toBeVisible();
  await page.getByLabel("Уточнение после раскрытия").fill("Синтетическое уточнение владельца.");
  await page.getByRole("button", { name: "Сохранить уточнение" }).click();
  await page.reload();
  await expect(page.getByLabel("Уточнение после раскрытия")).toHaveValue("Синтетическое уточнение владельца.");
  await page.getByRole("button", { name: "Посмотреть показатели пилота" }).click();
  await expect(page.getByRole("heading", { name: "Результаты пилота" })).toBeFocused();
  await expect(page.getByText("Продлить сравнение", { exact: true })).toBeVisible();
  await expect(page.locator(".pilot-stats").getByText("Ничьи", { exact: true }).locator("..")).toContainText("1 из 1");

  const alternate = new Date(Date.parse(`${day}T00:00:00Z`) - 2 * 86_400_000).toISOString().slice(0, 10);
  const ordinaryRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/brief" && url.searchParams.get("day") === alternate) ordinaryRequests.push(url.href);
  });
  const date = page.getByLabel("День сравнения");
  const openDate = page.getByRole("button", { name: "Открыть день" });
  const closedLimit = await date.getAttribute("max");
  expect(closedLimit).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  const notClosed = new Date(Date.parse(`${closedLimit}T00:00:00Z`) + 86_400_000).toISOString().slice(0, 10);
  await date.fill(notClosed);
  await openDate.click();
  expect(await date.evaluate((input: HTMLInputElement) => input.validity.rangeOverflow)).toBe(true);
  await expect(page.getByRole("heading", { name: "Оценка сохранена" })).toBeVisible();

  await date.fill(alternate);
  await date.press("Enter");
  await expect(page).toHaveURL(new RegExp(`day=${alternate}&returnDay=${day}$`));
  await expect(page.getByRole("heading", { name: "Сравнение обзоров" })).toBeFocused();
  await expect(page.getByRole("heading", { name: "Сравнение за день ещё не подготовлено" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Оценка сохранена" })).toHaveCount(0);
  await page.reload();
  await expect(date).toHaveValue(alternate);
  await page.getByRole("link", { name: "К обзору" }).click();
  await expect(page.getByLabel("День обзора")).toHaveValue(day);

  await opener.click();
  await expect(page.getByRole("heading", { name: "Оценка сохранена" })).toBeVisible();
  await date.fill(alternate);
  await openDate.click();
  await expect(page.getByRole("heading", { name: "Сравнение за день ещё не подготовлено" })).toBeVisible();
  await page.goBack();
  await expect(page.getByLabel("День обзора")).toHaveValue(day);
  await expect(opener).toBeFocused();
  expect(ordinaryRequests).toEqual([]);

  const directEntryRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/brief" && url.searchParams.get("day") === day) directEntryRequests.push(url.href);
  });
  await page.goto(`/?view=brief-comparison&day=${day}`);
  await expect(page.getByRole("heading", { name: "Оценка сохранена" })).toBeVisible();
  await date.fill(alternate);
  await openDate.click();
  await expect(page.getByRole("heading", { name: "Сравнение за день ещё не подготовлено" })).toBeVisible();
  await date.fill(day);
  await openDate.click();
  await page.getByRole("link", { name: "К обзору" }).click();
  await expect(page.getByLabel("День обзора")).toHaveValue(notClosed);
  expect(directEntryRequests).toEqual([]);
  expect(ordinaryRequests).toEqual([]);
});
