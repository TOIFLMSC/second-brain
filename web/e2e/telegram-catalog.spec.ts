import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

const catalogUrl = "**/sources/catalog";
const registrationsUrl = "**/sources/catalog/registrations";

async function openCatalog(page: Page) {
  await page.goto("/?view=source-kind");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  const chooser = page.locator("#choose-telegram");
  await chooser.focus();
  await chooser.press("Enter");
  await expect(page.getByRole("heading", { name: "Добавить источники Telegram" })).toBeFocused();
  return page.getByRole("searchbox", { name: "Поиск по названию" });
}

async function noOverflow(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
}

test("registers the reviewed Telegram batch and recovers after the committed response is lost", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  const search = await openCatalog(page);
  const news = page.getByRole("button", { name: /^Учебные новости ИИ/ });
  const laboratory = page.getByRole("button", { name: /^Учебная лаборатория/ });
  const publicForum = page.getByRole("button", { name: /^Учебный открытый форум/ });
  await expect(news).toBeVisible();
  for (const [width, fontSize] of [[320, 16], [390, 16], [768, 16], [1280, 16], [1920, 16], [390, 32], [320, 32]]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate((size) => { document.documentElement.style.fontSize = `${size}px`; }, fontSize);
    await noOverflow(page);
  }
  await news.click();
  await expect(news).toHaveAttribute("aria-pressed", "true");

  await search.fill("дальняя");
  const more = page.getByRole("button", { name: "Загрузить ещё", exact: true });
  await expect(news).toHaveCount(0);
  await expect(more).toBeEnabled();
  await expect(page.getByText("Совпадений нет.")).toHaveCount(0);
  const searchedPage = page.waitForRequest((request) => request.url().endsWith("/sources/catalog")
    && request.postDataJSON().query === "дальняя" && Boolean(request.postDataJSON().cursor));
  await more.click();
  await searchedPage;
  await expect(page.getByRole("button", { name: /Дальняя лента/ })).toBeFocused();
  await expect(page.getByRole("button", { name: /Убрать Учебные новости ИИ/ })).toBeVisible();
  await search.clear();
  await expect(news).toBeVisible();

  const manual = page.getByRole("button", { name: "Ввести адрес" });
  await manual.click();
  const address = page.getByLabel("Публичный адрес Telegram");
  await expect(address).toBeFocused();
  await address.fill("@fixture_draft");
  await page.route(catalogUrl, async (route) => {
    expect(route.request().postDataJSON().cursor).toBeTruthy();
    await route.fulfill({ status: 429, json: { detail: { code: "telegram_rate_limited", retry_after: 2 } } });
  }, { times: 1 });
  await more.click();
  const retry = page.getByRole("button", { name: "Повторить загрузку", exact: true });
  await expect(retry).toBeDisabled();
  await expect(address).toHaveValue("@fixture_draft");
  await expect(news).toHaveAttribute("aria-pressed", "true");
  await retry.click();
  await expect(page.getByRole("button", { name: /Дальняя лента/ })).toBeFocused();
  await page.getByRole("button", { name: "Закрыть ввод" }).click();
  await expect(manual).toBeFocused();

  await publicForum.click();
  await expect(page.getByRole("heading", { name: "Учебный открытый форум" })).toBeFocused();
  await page.getByRole("checkbox", { name: "Архив" }).check();
  await page.getByRole("radio", { name: "Все темы" }).check();
  await expect(page.getByRole("checkbox", { name: "Архив" })).toHaveCount(0);
  await page.getByRole("button", { name: "Подтвердить темы" }).click();
  await expect(publicForum).toBeFocused();
  await expect(page.getByRole("button", { name: /Убрать Учебный открытый форум · Все темы/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Убрать Учебный открытый форум · Архив/ })).toHaveCount(0);

  await laboratory.click();
  await expect(page.getByRole("heading", { name: "Учебная лаборатория" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(laboratory).toBeFocused();
  await laboratory.click();
  await expect(page.getByRole("radio", { name: "Все темы" })).toHaveCount(0);
  await page.getByRole("checkbox", { name: "Интеграции" }).check();
  await page.getByRole("button", { name: "Загрузить ещё темы" }).click();
  const models = page.getByRole("checkbox", { name: "Разбор моделей" });
  await expect(models).toBeFocused();
  await models.check();
  await noOverflow(page);
  await page.getByRole("button", { name: "Подтвердить темы" }).click();
  await expect(laboratory).toBeFocused();

  const review = page.getByRole("button", { name: "Проверить и добавить" });
  await review.click();
  const reviewTitle = page.getByRole("heading", { name: "Проверка выбранных областей" });
  await expect(reviewTitle).toBeFocused();
  await expect(page.getByText(/Разбор моделей · ID 62/)).toBeVisible();
  await expect(page.getByText(/Нужен допуск/)).toHaveCount(0);
  await noOverflow(page);
  await page.getByRole("button", { name: "Вернуться к выбору" }).click();
  await expect(review).toBeFocused();
  await review.click();
  let submissions = 0;
  let requestId = "";
  await page.route(registrationsUrl, async (route) => {
    submissions++;
    const body = route.request().postDataJSON();
    requestId = body.request_id;
    expect(body.sources).toEqual([
      { peer_id: "526", peer_kind: "channel", username: "fixture_catalog_news", topic_id: null },
      { peer_id: "527", peer_kind: "supergroup", username: "fixture_catalog_open", topic_id: null },
      { peer_id: "528", peer_kind: "supergroup", username: null, topic_id: "61" },
      { peer_id: "528", peer_kind: "supergroup", username: null, topic_id: "62" },
    ]);
    const response = await route.fetch();
    expect(response.status(), await response.text()).toBe(201);
    await route.abort("connectionreset");
  });
  await page.getByRole("button", { name: "Добавить источники", exact: true }).click();
  await expect(page.getByText(/Ответ о сохранении не получен/)).toBeFocused();
  await expect(page.getByText(/Разбор моделей · ID 62/)).toBeVisible();
  await noOverflow(page);
  const recovered = page.waitForResponse((response) => response.url().endsWith(`/sources/catalog/registrations/${requestId}`)
    && response.request().method() === "GET");
  await page.getByRole("button", { name: "Проверить результат" }).click();
  const receipt = await (await recovered).json();
  expect(receipt.sources.map((row: { mode: string }) => row.mode)).toEqual(["deny", "deny", "deny", "deny"]);
  await expect(page.getByText(/Источники добавлены \(4\)/)).toBeFocused();
  expect(submissions).toBe(1);
  await page.getByRole("link", { name: "К источникам" }).click();
  await expect(page.getByRole("link", { name: /Учебная лаборатория.*Тема ID 62/ })).toBeVisible();
});

test("requires a fresh topic choice after a rejected scope and preserves the manual path when offline", async ({ page }) => {
  await openCatalog(page);
  const lab = page.getByRole("button", { name: /^Учебная лаборатория/ });
  await lab.click();
  await page.getByRole("checkbox", { name: "Устаревшая тема" }).check();
  await page.getByRole("button", { name: "Подтвердить темы" }).click();
  await page.getByRole("button", { name: "Проверить и добавить" }).click();
  await page.getByRole("button", { name: "Добавить источники", exact: true }).click();
  await expect(page.getByText(/Источник или тема изменились/)).toBeFocused();
  await page.getByRole("button", { name: "Вернуться к выбору" }).click();
  await expect(page.getByRole("heading", { name: "Учебная лаборатория" })).toBeFocused();
  await expect(page.getByRole("checkbox", { name: "Интеграции" })).toBeVisible();
  await expect(page.getByRole("checkbox", { name: "Устаревшая тема" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(lab).toBeFocused();
  await expect(page.getByRole("button", { name: "Проверить и добавить" })).toBeDisabled();
  await page.getByRole("button", { name: /Убрать Учебная лаборатория · Устаревшая тема/ }).click();
  await expect(page.getByRole("searchbox")).toBeFocused();

  await page.route(catalogUrl, (route) => route.fulfill({ status: 503, json: { detail: { code: "telegram_session_unavailable" } } }));
  await page.reload();
  await expect(page.getByText("Сессия Telegram не подключена.")).toBeVisible();
  await page.getByRole("button", { name: "Ввести адрес" }).click();
  const address = page.getByLabel("Публичный адрес Telegram");
  await expect(address).toBeFocused();
  await address.fill("@fixture_browser_editorial");
  await address.press("Enter");
  await expect(page.getByRole("heading", { name: "Учебная редакция" })).toBeFocused();
});

test("retries the same command after a missing receipt and an in-app return", async ({ page }) => {
  const search = await openCatalog(page);
  await search.fill("дальняя");
  await page.getByRole("button", { name: "Загрузить ещё", exact: true }).click();
  await page.getByRole("button", { name: /Дальняя лента/ }).press("Enter");
  await page.getByRole("button", { name: "Проверить и добавить" }).click();
  const commands: unknown[] = [];
  await page.route(registrationsUrl, async (route) => {
    commands.push(route.request().postDataJSON());
    if (commands.length === 1) await route.abort("connectionreset");
    else await route.continue();
  });
  await page.getByRole("button", { name: "Добавить источники", exact: true }).click();
  await expect(page.getByRole("button", { name: "Проверить результат" })).toBeVisible();
  await page.goBack();
  const choose = page.locator("#choose-telegram");
  await expect(choose).toBeFocused();
  await choose.press("Enter");
  await expect(page.getByText("Дальняя лента", { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText("Дальняя лента", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Проверить результат" }).click();
  await expect(page.getByText(/Результат пока не найден/)).toBeFocused();
  await page.getByRole("button", { name: "Повторить отправку" }).click();
  await expect(page.getByText(/Источники добавлены \(1\)/)).toBeFocused();
  expect(commands).toHaveLength(2);
  expect(commands[0]).toEqual(commands[1]);
});

test("keeps focus in the manual field and renews a stale forum through the catalog", async ({ page }) => {
  await openCatalog(page);
  let releasePage = () => {};
  const delayed = new Promise<void>((resolve) => { releasePage = resolve; });
  await page.route(catalogUrl, async (route) => {
    if (!route.request().postDataJSON().cursor) { await route.continue(); return; }
    const response = await route.fetch();
    await delayed;
    await route.fulfill({ response });
  });
  await page.getByRole("button", { name: "Загрузить ещё", exact: true }).click();
  await page.getByRole("button", { name: "Ввести адрес" }).click();
  const address = page.getByLabel("Публичный адрес Telegram");
  await address.fill("@fixture_draft");
  releasePage();
  await expect(page.getByRole("button", { name: /^Дальняя лента/ })).toBeVisible();
  await expect(address).toBeFocused();
  await page.getByRole("button", { name: "Закрыть ввод" }).click();

  const topicUrl = "**/sources/catalog/topics";
  await page.route(topicUrl, (route) => route.fulfill({ status: 409, json: { detail: { code: "stale_catalog_cursor" } } }), { times: 1 });
  const laboratory = page.getByRole("button", { name: /^Учебная лаборатория/ });
  await laboratory.click();
  await expect(page.getByText("Список изменился. Обновите его.")).toBeVisible();
  await page.getByRole("button", { name: "Обновить список источников" }).click();
  const search = page.getByRole("searchbox");
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("Учебная лаборатория");

  let topicRequests = 0;
  await page.route(topicUrl, (route) => {
    topicRequests++;
    return topicRequests === 1 ? route.fulfill({ status: 429, json: { detail: { code: "telegram_rate_limited", retry_after: 2 } } })
      : route.continue();
  });
  await laboratory.click();
  await expect(page.getByRole("status").filter({ hasText: /Telegram ограничил запросы/ })).toBeVisible();
  await page.keyboard.press("Escape");
  await laboratory.click();
  await expect(page.getByRole("status").filter({ hasText: /Telegram ограничил запросы/ })).toBeVisible();
  expect(topicRequests).toBe(1);
  await expect(page.getByRole("checkbox", { name: "Интеграции" })).toBeVisible();
  expect(topicRequests).toBe(2);
});
