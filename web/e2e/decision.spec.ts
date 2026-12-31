import { expect, test } from "@playwright/test";
import { dateLabel } from "../src/api";

const sourceId = "81a8b326-2d60-477d-9998-1c9a8d7fbe01";
const grantId = "38c4e493-d1be-42a4-9cb6-7a54187fe002";

test("records an owner refusal and blocks a second action from the old edition", async ({ page, context }) => {
  await page.goto("/");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Входящие" })).toBeVisible();
  await page.getByRole("link", { name: "Проекты", exact: true }).click();
  const projectName = page.getByLabel("Название", { exact: true });
  const addProject = page.getByRole("link", { name: "Добавить проект" });
  await expect(projectName.or(addProject)).toBeVisible();
  if (await addProject.isVisible()) {
    await addProject.click();
    await page.getByRole("link", { name: "Создать вручную" }).click();
  }
  await projectName.fill("Приложение напоминаний");
  await page.getByLabel("Цель", { exact: true }).fill("Сохранить локальное время");
  await page.getByLabel("Вопрос", { exact: true }).fill("Сохранится ли время при переносе?");
  await page.getByRole("button", { name: "Подтвердить вопрос" }).click();
  await expect(page.getByText("Паспорт подтверждён")).toBeVisible();
  const projectId = new URL(page.url()).searchParams.get("id");
  await page.getByRole("link", { name: "Входящие", exact: true }).click();
  await page.getByLabel("Проект", { exact: true }).selectOption(projectId!);
  await page.getByRole("link", { name: "Добавить находку" }).click();
  await page.getByLabel("Название", { exact: true }).fill("Документация экспорта");
  await page.getByLabel("Ссылка на источник").fill("https://example.test/reminders");
  await page.getByLabel("Заметка", { exact: true }).fill("Исходная зона не входит в формат.");
  const manual = page.waitForRequest((request) => request.method() === "POST" &&
    new URL(request.url()).pathname === "/inbox/captures");
  await page.getByRole("button", { name: "Добавить во входящие" }).click();
  const captureRequest = (await manual).postDataJSON().request_id as string;
  await expect(page.getByRole("article", { name: "Карточка находки" })
    .getByText("Ожидает обработки", { exact: true })).toBeVisible();
  const captureId = new URL(page.url()).searchParams.get("id");
  const session = await page.request.get("/session");
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const seed = {
    project_id: projectId, title: "Перенос напоминаний без сдвига по времени",
    next_step: "Сравнить экспорт в двух часовых поясах.",
  };
  const first = await page.request.post("/testing/proposals", {
    headers, data: { ...seed, capture_id: captureId, summary: "Экспорт хранит только UTC." },
  });
  expect(first.status()).toBe(201);
  const { idea_id: id } = await first.json();
  await page.getByRole("link", { name: "К входящим" }).click();
  const ideaLink = page.getByRole("link", { name: /Перенос напоминаний без сдвига/ });
  await expect(ideaLink).toBeVisible();
  await ideaLink.press("Enter");
  await expect(page.getByRole("heading", { name: seed.title })).toBeVisible();
  await expect(page.locator("#detail-title")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(ideaLink).toBeFocused();
  await expect(page.getByLabel("Проект", { exact: true })).toHaveValue(projectId!);
  await ideaLink.press("Enter");
  await page.getByText("Фрагмент источника").click();
  await expect(page.getByText("Исходная зона не входит в формат.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Открыть публикацию" }))
    .toHaveAttribute("href", "https://example.test/reminders");

  const stale = await context.newPage();
  await stale.goto(`/?view=idea&id=${id}&version=1`);
  await stale.getByRole("button", { name: "Отклонить предложение" }).click();
  await stale.getByLabel("Причина", { exact: true }).fill("Проверить часовой пояс");
  await stale.getByLabel("Когда вернуться к предложению").fill("Когда появится зона IANA");

  await page.getByRole("button", { name: "Отклонить предложение" }).click();
  const reason = page.getByLabel("Причина", { exact: true });
  await reason.fill("Нет исходной зоны");
  await reason.press("Enter");
  await expect(reason).toHaveValue("Нет исходной зоны\n");
  await page.getByLabel("Когда вернуться к предложению").fill("Экспорт включает зону IANA");
  const decisionResponse = page.waitForResponse((response) =>
    response.request().method() === "POST" && new URL(response.url()).pathname === "/decisions");
  await page.getByRole("button", { name: "Сохранить отказ" }).click();
  const decision = await (await decisionResponse).json();
  await expect(page.getByRole("heading", { name: `Решение от ${dateLabel(decision.decided_at)}` })).toBeVisible();
  const searchCapture = await page.request.post("/inbox/captures", {
    headers, data: {
      request_id: crypto.randomUUID(), project_id: projectId, title: "Учебная проверка восстановления курсора",
      origin: "https://example.test/offset", note: "Повтор чтения на локальной выборке.",
    },
  });
  expect(searchCapture.status()).toBe(201);
  const searchProposal = await page.request.post("/testing/proposals", { headers, data: {
    ...seed, capture_id: (await searchCapture.json()).capture_id, title: "Учебная проверка восстановления курсора",
    summary: "Замер выполнен до отключения.",
  } });
  expect(searchProposal.status()).toBe(201);
  const searchDecision = await page.request.post("/decisions", { headers, data: {
    proposal_id: (await searchProposal.json()).proposal_id, expected_version: 1, action_key: crypto.randomUUID(),
    reason: "Возврат с курсора не измеряли", return_condition: "После обрыва читается последний курсор.",
  } });
  expect(searchDecision.status()).toBe(201);
  await page.setViewportSize({ width: 390, height: 840 });
  await page.keyboard.press("Control+k");
  const search = page.getByRole("dialog", { name: "Поиск" });
  const searchInput = search.getByLabel("Причина решения или код");
  await expect(searchInput).toBeFocused();
  await searchInput.fill("Нет исходной зоны");
  const searchResult = search.getByRole("link", { name: seed.title });
  await expect(searchResult).toBeVisible();
  for (const [width, fontSize] of [[320, 16], [390, 16], [736, 16], [1024, 16], [1440, 16], [320, 32], [390, 32]]) {
    await page.setViewportSize({ width, height: 840 });
    await page.evaluate((size) => { document.documentElement.style.fontSize = `${size}px`; }, fontSize);
    await expect(search.getByRole("button", { name: "Закрыть" })).toBeVisible();
    expect(await search.evaluate((dialog) => dialog.scrollWidth)).toBe(await search.evaluate((dialog) => dialog.clientWidth));
  }
  await page.setViewportSize({ width: 390, height: 840 });
  await page.evaluate(() => { document.documentElement.style.removeProperty("font-size"); });
  await page.keyboard.press("ArrowDown");
  await expect(searchResult).toBeFocused();
  await page.keyboard.press("Enter");
  await page.keyboard.press("Control+k");
  await searchInput.fill("Возврат с курсора");
  const nestedResult = search.getByRole("link", { name: "Учебная проверка восстановления курсора" });
  await expect(nestedResult).toBeVisible();
  await nestedResult.click();
  await page.getByRole("link", { name: "К результатам поиска" }).click();
  await expect(searchInput).toHaveValue("Возврат с курсора");
  await expect(nestedResult).toBeFocused();
  await page.keyboard.press("Escape");
  await page.getByRole("link", { name: "К результатам поиска" }).click();
  await expect(searchInput).toHaveValue("Нет исходной зоны");
  await expect(searchResult).toBeFocused();
  await page.keyboard.press("Enter");
  await page.getByRole("link", { name: "Открыть редакцию 1" }).click();
  expect(new URL(page.url()).pathname).toBe(`/ideas/${id}`);
  const direct = await context.newPage();
  await direct.goto(`/ideas/${id}`);
  await expect(direct.getByRole("heading", { name: seed.title })).toBeVisible();
  await expect(direct.getByRole("link", { name: "К входящим" })).toBeVisible();
  await direct.close();
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", { value: {
      writeText: async () => { throw new DOMException("Denied by browser", "NotAllowedError"); },
    } });
  });
  await page.getByRole("button", { name: "Подготовить черновик для Codex" }).click();
  await expect(page.getByRole("heading", { name: "Черновик для Codex" })).toBeFocused();
  await expect(page.getByRole("article", { name: "Текст черновика" })).toContainText("Экспорт включает зону IANA");
  const copy = page.waitForResponse((response) => response.url().endsWith("/handoffs") && response.status() === 200);
  await page.getByRole("button", { name: "Скопировать черновик" }).click();
  await expect(page.getByLabel("Текст для ручного копирования")).toHaveValue((await (await copy).json()).markdown);

  const advanced = await page.request.post("/testing/advance-week", { headers });
  expect(advanced.status()).toBe(200);
  const { now } = await advanced.json();
  expect(Date.parse(now) - Date.parse(decision.decided_at)).toBeGreaterThanOrEqual(7 * 24 * 60 * 60 * 1000);
  const capture = await page.request.post("/captures", {
    headers, data: {
      source_id: sourceId, policy_ref: grantId, external_key: `manual:${captureRequest}`,
      delivery_key: crypto.randomUUID(), source_order: 2, occurred_at: now,
      origin: "https://example.test/reminders", operation: "analyze", owner_selected: true,
      note: "Экспорт включает зону IANA.", project_id: projectId,
    },
  });
  expect(capture.status()).toBe(201);
  const edition = await page.request.post("/testing/proposals", {
    headers, data: { ...seed, capture_id: (await capture.json()).capture_id, idea_id: id,
      summary: "Экспорт включает зону IANA." },
  });
  expect(edition.status()).toBe(201);
  await page.getByRole("button", { name: "Скопировать черновик" }).click();
  await expect(page.getByRole("article", { name: "Текст черновика" })).toHaveCount(0);
  await expect(page.getByLabel("Текст для ручного копирования")).toHaveCount(0);
  await expect(page.getByText("Основание или паспорт изменились", { exact: false })).toBeVisible();
  const conflict = stale.waitForResponse((response) =>
    response.request().method() === "POST" && new URL(response.url()).pathname === "/decisions");
  await stale.getByRole("button", { name: "Сохранить отказ" }).click();
  expect((await conflict).status()).toBe(409);
  await stale.getByRole("link", { name: "Сравнить редакции" }).click();
  await expect(stale.getByText("Экспорт хранит только UTC.", { exact: true })).toBeVisible();
  await expect(stale.getByText("Экспорт включает зону IANA.", { exact: true })).toBeVisible();
  await stale.getByRole("link", { name: "Открыть редакцию 2" }).click();
  await expect(stale.getByLabel("Причина", { exact: true })).toHaveValue("Проверить часовой пояс");
  await expect(stale.getByRole("button", { name: "Сохранить отказ" })).toBeVisible();
  const desktop = await context.newPage();
  await desktop.setViewportSize({ width: 1280, height: 900 });
  await desktop.goto(`/?view=idea&id=${id}&version=2&project=${projectId}`);
  await expect(desktop.getByRole("complementary", { name: "Находки" })).toBeVisible();
  await expect(desktop.getByRole("heading", { name: seed.title })).toBeVisible();
  await expect(desktop.getByRole("link", { name: "Сравнить редакции" })).toBeVisible();
  expect(await desktop.evaluate(() => document.documentElement.scrollWidth)).toBe(1280);
  await desktop.close();
  await page.getByRole("navigation", { name: "Разделы" }).getByRole("link", { name: "Решения", exact: true }).click();
  await page.getByLabel("Причина решения").fill("исходной зоны");
  await page.getByLabel("Дата решения").fill(decision.decided_at.slice(0, 10));
  await page.getByRole("button", { name: "Найти" }).click();
  await expect(page.locator(".ledger li")).toHaveCount(1);
  await page.locator(".ledger").getByRole("link", { name: seed.title }).click();
  await expect(page.getByText("Нет исходной зоны", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "К решениям" }).click();
  await expect(page.getByLabel("Причина решения")).toHaveValue("исходной зоны");

  const secondProject = await page.request.post("/projects", {
    headers, data: { name: "Очередь заметок", question: "Сохраняется ли место в списке?" },
  });
  expect(secondProject.status()).toBe(201);
  const { id: queue } = await secondProject.json();
  const missing = await page.request.post("/inbox/captures", {
    headers, data: {
      request_id: crypto.randomUUID(), project_id: queue, title: "Правила повторений",
      origin: "https://example.test/recurrences", note: "В формате описана общая схема.",
    },
  });
  expect(missing.status()).toBe(201);
  expect((await page.request.post(`/projects/${queue}/confirm`, { headers })).status()).toBe(201);
  const incomplete = await page.request.post("/testing/proposals", {
    headers, data: {
      project_id: queue, capture_id: (await missing.json()).capture_id,
      title: "Экспорт признаков повторения", summary: "В источнике описана общая схема.",
      next_step: "Найти пример экспорта с исключением.",
      missing_evidence: "Нужен пример с исключением для одной даты.",
    },
  });
  expect(incomplete.status()).toBe(201);
  const incompletePage = await context.newPage();
  await incompletePage.goto(`/?view=idea&id=${(await incomplete.json()).idea_id}`);
  await expect(incompletePage.getByText("Недостаточно данных. Нужен пример с исключением для одной даты.",
    { exact: true })).toBeVisible();
  await expect(incompletePage.getByRole("button", { name: "Отклонить предложение" })).toHaveCount(0);
  await incompletePage.close();
  for (let index = 0; index < 41; index++) {
    const saved = await page.request.post("/inbox/captures", {
      headers, data: {
        request_id: crypto.randomUUID(), project_id: queue,
        title: index === 1 ? "Д".repeat(160) : `Учебная находка №${index}`,
        origin: "https://example.test/queue", note: "Синтетическая заметка для пагинации.",
      },
    });
    expect(saved.status()).toBe(201);
  }
  const paging = await context.newPage();
  await paging.goto(`/?view=inbox&project=${queue}`);
  const more = paging.getByRole("button", { name: "Ещё находки" });
  await more.press("Enter");
  const firstItem = paging.getByRole("link", { name: /Учебная находка №0/ });
  await expect(firstItem).toBeFocused();
  expect(await paging.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
  await firstItem.press("Enter");
  await expect(paging.locator("#detail-title")).toBeFocused();
  await paging.keyboard.press("Escape");
  await expect(firstItem).toBeFocused();
  await paging.close();

  expect((await stale.request.delete("/session", { headers })).status()).toBe(204);
  const returnTo = stale.url();
  await stale.reload();
  await expect(stale.getByRole("heading", { name: "Вход", exact: true })).toBeVisible();
  await expect(stale.getByRole("heading", { name: seed.title })).toHaveCount(0);
  await stale.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await stale.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(stale).toHaveURL(returnTo);
  await expect(stale.getByRole("heading", { name: seed.title })).toBeVisible();
  const refreshed = {
    "X-CSRF-Token": (await (await stale.request.get("/session")).json()).csrf_token,
  };
  await stale.getByRole("button", { name: "Отклонить предложение" }).click();
  await stale.getByLabel("Причина", { exact: true }).fill("Проверить ещё раз");
  await stale.getByLabel("Когда вернуться к предложению").fill("При новом условии");
  expect((await stale.request.post(`/sources/${sourceId}/revoke`, { headers: refreshed })).status()).toBe(200);
  await stale.getByRole("button", { name: "Сохранить отказ" }).click();
  await expect(stale.getByRole("heading", { name: "Доступ ограничен" })).toBeVisible();
  await expect(stale.getByText(seed.title, { exact: true })).toHaveCount(0);
  await expect(stale.getByLabel("Причина", { exact: true })).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Решений не найдено" })).toBeVisible();
  await expect(page.getByText("Нет исходной зоны", { exact: true })).toHaveCount(0);
  await stale.goto(`/?view=idea&id=${id}&version=1`);
  await expect(stale.getByRole("heading", { name: "Доступ ограничен" })).toBeVisible();
  await expect(stale.getByText(seed.title, { exact: true })).toHaveCount(0);
});
