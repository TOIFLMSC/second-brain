import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

const first = "Кэш для рабочего vault";
const boundary = "Порог размера вложения";
const neighbor = "Отдельный архив";
const parent = "Поздний ответ";
const reply = "Ответ на поздний ответ";
const sourceBody = "Вымышленный ответ относится к порогу размера.";

async function signIn(page: Page) {
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "Разделы" })).toBeVisible();
  return { "X-CSRF-Token": (await (await page.request.get("/session")).json()).csrf_token };
}

const inboxBatch = (page: Page, title: string) => page.locator(".inbox-list").getByRole("link", { name: new RegExp(title) });
const card = (page: Page) => page.getByRole("article", { name: /.+/ }).filter({ has: page.locator("#detail-title") });

async function fixture(page: Page, analysis = false) {
  await page.goto("/?view=inbox");
  const headers = await signIn(page);
  const created = await page.request.post("/projects", {
    headers, data: { name: "Учебная пачка сообщений", question: "Как разделить учебные материалы?" },
  });
  expect(created.status()).toBe(201);
  const { id: project } = await created.json();
  expect((await page.request.post(`/projects/${project}/confirm`, { headers })).status()).toBe(201);
  const setup = await page.request.post(`/testing/${analysis ? "telegram-analysis-fixture" : "telegram-batch-fixture"}/${project}`, { headers });
  expect(setup.status()).toBe(200);
  const { source_id: source } = await setup.json();
  await page.goto(`/?view=inbox&project=${project}`);
  await expect(inboxBatch(page, first)).toBeVisible();
  return { project, source, headers };
}

async function revoke(page: Page, source: string) {
  const session = await page.request.get("/session");
  if (!session.ok()) return;
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  expect((await page.request.post(`/sources/${source}/revoke`, { headers })).status()).toBe(200);
}

async function previewSplit(page: Page) {
  await card(page).getByRole("link", { name: "Разделить пачку", exact: true }).press("Enter");
  const choice = page.getByRole("radio", { name: new RegExp(boundary) });
  await expect(choice).toBeChecked();
  await page.getByRole("button", { name: "Посмотреть состав" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Проверить разделение" })).toBeVisible();
  await expect(card(page).locator(".trail")).toContainText("4 сообщения");
  await expect(page.locator(".batch-comparison section").last()).toContainText(reply);
}

test("runs the joint analysis from Web, resumes it after reload and keeps its exact citations private", async ({ page }) => {
  test.setTimeout(60_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  const { project, source, headers } = await fixture(page, true);
  const fixtureAction = async (action: string) => {
    const result = await page.request.post(`/testing/telegram-analysis/${source}/${action}`, { headers });
    expect(result.ok()).toBe(true);
    return result.json();
  };
  let submissions = 0;
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().includes(`/telegram-batches/${source}/`) && request.url().endsWith("/analysis")) submissions++;
  });
  try {
    await inboxBatch(page, first).press("Enter");
    const launch = () => card(page).getByRole("link", { name: "Разобрать пачку" });
    await launch().press("Enter");
    await expect(card(page)).toContainText("В OpenAI отправится текст из этой редакции");
    await expect(card(page)).toContainText("4 сообщения");
    await page.goBack();
    await expect(launch()).toBeFocused();
    await launch().press("Enter");
    await page.route(/\/telegram-batches\/[^/]+\/[^/]+\/analysis$/, (route) => route.fulfill({
      status: 409, json: { detail: { code: "analysis_not_started" } },
    }), { times: 1 });
    await page.getByRole("button", { name: "Отправить на разбор" }).press("Enter");
    await expect(page.getByRole("heading", { name: "Отправку можно повторить" })).toBeVisible();
    expect((await fixtureAction("status")).calls).toBe(0);
    await page.reload();
    await page.getByRole("link", { name: "Проверить перед повтором" }).press("Enter");
    await page.getByRole("button", { name: "Отправить на разбор" }).press("Enter");
    await expect.poll(async () => (await fixtureAction("status")).awaiting_body).toBe(true);
    await expect(page.getByRole("heading", { name: "Разбор выполняется" })).toBeVisible();
    await page.reload();
    await expect(page.getByRole("heading", { name: "Разбор выполняется" })).toBeVisible();
    expect(submissions).toBe(2);
    await fixtureAction("release");
    await expect(page.getByRole("heading", { name: "Проверить место до переноса" })).toBeVisible();
    await expect(inboxBatch(page, first)).toContainText("Разбор готов");
    expect((await fixtureAction("status")).calls).toBe(1);
    expect(submissions).toBe(2);

    for (const [width, scale] of [[320, 100], [375, 100], [768, 100], [1280, 100], [1920, 100], [375, 200], [768, 200]]) {
      await page.setViewportSize({ width, height: 900 });
      const fits = await page.evaluate((percent) => {
        document.documentElement.style.fontSize = `${percent}%`;
        return document.documentElement.scrollWidth <= document.documentElement.clientWidth;
      }, scale);
      expect(fits).toBe(true);
      if (width === 768 && scale === 200) await expect(page.locator(".inbox-list")).toBeHidden();
    }
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ""; });

    const batch = new URL(page.url()).searchParams.get("id");
    const origin = `/telegram-batches/${source}/${batch}`;
    const current = await (await page.request.get(`${origin}?version=1`)).json();
    const status = await (await page.request.get(`${origin}/analysis/status?version=1`)).json();
    expect(status.state).toBe("ready");
    expect(status.result.finding.evidence).toHaveLength(2);
    expect(status.result.finding.evidence.map((quote: { message_id: number; revision_id: string }) => [quote.message_id, quote.revision_id]))
      .toEqual(current.messages.slice(0, 2).map((message: { message_id: number; revision_id: string }) => [message.message_id, message.revision_id]));
    await expect(page.locator(".batch-citations blockquote")).toHaveCount(2);
    for (const [index, title, id] of [[1, first, 101], [2, boundary, 102]] as const) {
      await page.getByRole("link", { name: title, exact: true }).press("Enter");
      await expect(page.getByRole("heading", { name: "Сообщение из разбора" })).toBeVisible();
      await expect(page.locator(`#batch-cited-${id}`)).toBeFocused();
      await expect(page.locator(`#batch-cited-${id} blockquote`)).toContainText(status.result.finding.evidence[index - 1].quote);
      await page.getByRole("link", { name: "К разбору", exact: true }).press("Enter");
      await expect(page.locator(`#batch-citation-${index}`)).toBeFocused();
    }

    await page.getByRole("link", { name: "К составу пачки", exact: true }).click();
    await expect(page.getByRole("link", { name: "Открыть разбор" })).toBeFocused();
    const split = await page.request.post(`/telegram-batches/${source}/preview`, {
      headers, data: { action: "split", batch: { batch_id: batch, version: 1 }, before_message_id: 102 },
    });
    expect(split.ok()).toBe(true);
    const { fingerprint } = await split.json();
    const change = await page.request.post(`/telegram-batches/${source}/operations`, {
      headers, data: { id: crypto.randomUUID(), fingerprint, draft: { action: "split", batch: { batch_id: batch, version: 1 }, before_message_id: 102 } },
    });
    expect(change.status()).toBe(201);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await page.getByRole("link", { name: "История состава" }).click();
    await page.getByRole("link", { name: "Разбор редакции 1" }).click();
    await expect(card(page)).toContainText("Редакция 1 · Предыдущий разбор");
    await expect(page.locator(".batch-citations blockquote")).toHaveCount(2);
    await page.getByRole("link", { name: boundary, exact: true }).click();
    await expect(page.locator("#batch-cited-102 blockquote")).toBeVisible();
    const inboxPage = await page.context().newPage();
    await inboxPage.setViewportSize({ width: 1280, height: 900 });
    try {
      await inboxPage.goto(`/?view=inbox&project=${project}`);
      await expect(inboxPage.locator(".inbox-preview .batch-timeline").first()).toBeVisible();
      await revoke(inboxPage, source);
      await Promise.all([page, inboxPage].map((tab) => tab.evaluate(() => window.dispatchEvent(new Event("focus")))));
      await expect(inboxPage.locator(".inbox-preview .batch-timeline")).toHaveCount(0);
      await expect(inboxBatch(inboxPage, first)).toHaveCount(0);
      await expect(page.locator("#batch-cited-102")).toHaveCount(0);
      await expect(page.getByRole("heading", { name: "Пачка недоступна" })).toBeVisible();
    } finally { await inboxPage.close(); }
  } finally {
    await fixtureAction("cleanup");
    await revoke(page, source);
  }
});

test("opens exact replies, previews a split and recovers the committed operation after reload", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  const { project, source } = await fixture(page);
  try {
    await inboxBatch(page, first).press("Enter");
    await expect(page.getByRole("heading", { name: first })).toBeVisible();
    const replyLink = card(page).getByRole("link", { name: parent, exact: true });
    await replyLink.press("Enter");
    await expect(page.locator("#batch-composition-106")).toBeFocused();
    await expect(page.getByText(sourceBody)).toBeVisible();
    await previewSplit(page);

    let unblock = () => {};
    let acknowledge = () => {};
    const blocked = new Promise<void>((resolve) => { unblock = resolve; });
    const requested = new Promise<void>((resolve) => { acknowledge = resolve; });
    await page.route(/\/telegram-batches\/[^/?]+\/[^/?]+\?version=\d+$/, async (route) => {
      const response = await route.fetch();
      acknowledge();
      await blocked;
      await route.fulfill({ response });
    }, { times: 1 });
    try {
      await page.keyboard.press("Escape");
      await requested;
      await expect(page.getByText("Загружаем состав…")).toBeVisible();
    } finally { unblock(); }
    await expect(page.getByRole("radio", { name: new RegExp(boundary) })).toBeChecked();
    await expect(page.getByRole("button", { name: "Посмотреть состав" })).toBeFocused();
    await page.getByRole("button", { name: "Посмотреть состав" }).press("Enter");
    await expect(page.locator(".batch-comparison section").last()).toContainText(reply);
    const sizes = [[320, 100], [375, 100], [768, 100], [1280, 100], [1920, 100], [375, 200], [768, 200]];
    for (const [width, textSize] of sizes) {
      await page.setViewportSize({ width, height: 900 });
      const layout = await page.evaluate((size) => {
        document.documentElement.style.fontSize = `${size}%`;
        return { width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth };
      }, textSize);
      expect(layout.scroll).toBeLessThanOrEqual(layout.width);
    }
    await page.setViewportSize({ width: 375, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ""; });
    const screenshot = test.info().outputPath("split-preview-375.png");
    await page.screenshot({ path: screenshot, fullPage: true });
    await test.info().attach("split-preview-375", { path: screenshot, contentType: "image/png" });
    const previewUrl = page.url();

    let response: number | undefined;
    await page.route("**/telegram-batches/*/operations", async (route) => {
      response = (await route.fetch()).status();
      await route.abort("connectionreset");
    }, { times: 1 });
    await page.getByRole("button", { name: "Разделить пачку", exact: true }).click();
    await expect(page.getByText("Сохранение не подтверждено.")).toBeVisible();
    expect(response).toBe(201);
    const receiptUrl = page.url();
    await page.reload();
    await expect(page.getByRole("heading", { name: "Разделение сохранено" })).toBeVisible();
    expect(page.url()).toBe(receiptUrl);
    await page.getByRole("link", { name: "Открыть новую пачку" }).click();
    await expect(page.getByRole("heading", { name: boundary })).toBeVisible();
    await expect(card(page).getByText(reply, { exact: true })).toBeVisible();
    await expect(card(page).getByText(first, { exact: true })).toHaveCount(0);
    await card(page).getByRole("link", { name: "К входящим" }).click();
    await expect(inboxBatch(page, first)).toBeFocused();
    await expect(page.getByLabel("Проект", { exact: true })).toHaveValue(project);

    await inboxBatch(page, first).press("Enter");
    await card(page).getByRole("link", { name: "История состава" }).click();
    await page.getByRole("link", { name: `${first} · редакция 1` }).click();
    await expect(card(page).getByText("Редакция 1 · Предыдущий состав")).toBeVisible();
    await expect(card(page).getByText(reply, { exact: true })).toBeVisible();
    await expect(card(page).getByRole("link", { name: "Разделить пачку" })).toHaveCount(0);

    await page.goto(previewUrl);
    await expect(page.getByRole("heading", { name: "Состав изменился" })).toBeVisible();
    await expect(page.locator(".batch-comparison")).toHaveCount(0);
    await page.getByRole("link", { name: "Открыть актуальный состав" }).click();
    await expect(card(page).getByText("Редакция 2", { exact: true })).toBeVisible();
  } finally { await revoke(page, source); }
});

test("retries an uncommitted merge with the same command and hides data after session expiry and revocation", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.clock.install();
  const { source } = await fixture(page);
  try {
    await inboxBatch(page, first).click();
    await card(page).getByRole("link", { name: "Объединить с другой" }).click();
    await page.getByRole("radio", { name: new RegExp(neighbor) }).check();
    await page.getByRole("button", { name: "Посмотреть состав" }).click();
    await expect(page.getByRole("heading", { name: "Общая пачка · 6 сообщений" })).toBeVisible();
    await page.getByRole("link", { name: "Назад к выбору" }).click();
    await expect(page.getByRole("radio", { name: new RegExp(neighbor) })).toBeChecked();
    await expect(page.getByRole("button", { name: "Посмотреть состав" })).toBeFocused();
    await page.getByRole("button", { name: "Посмотреть состав" }).click();

    let sent: unknown;
    await page.route("**/telegram-batches/*/operations", async (route) => {
      sent = route.request().postDataJSON();
      await route.abort("connectionreset");
    }, { times: 1 });
    await page.getByRole("button", { name: "Объединить пачки", exact: true }).click();
    await expect(page.getByText("Сохранение не подтверждено.")).toBeVisible();
    await page.reload();
    await expect(page.getByText("Квитанция пока не найдена.")).toBeVisible();
    const repeated = page.waitForRequest((request) => request.method() === "POST" && request.url().endsWith("/operations"));
    await page.getByRole("button", { name: "Повторить отправку" }).click();
    expect((await repeated).postDataJSON()).toEqual(sent);
    await expect(page.getByRole("heading", { name: "Объединение сохранено" })).toBeVisible();
    await page.getByRole("link", { name: "Открыть текущий состав" }).click();
    await expect(card(page).getByText(neighbor, { exact: true })).toBeVisible();
    const batchUrl = page.url();

    const headers = { "X-CSRF-Token": (await (await page.request.get("/session")).json()).csrf_token };
    expect((await page.request.delete("/session", { headers })).status()).toBe(204);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByRole("heading", { name: "Вход" })).toBeVisible();
    await expect(page.getByText(neighbor, { exact: true })).toHaveCount(0);
    await signIn(page);
    await expect(card(page).getByText(neighbor, { exact: true })).toBeVisible();
    expect(page.url()).toBe(batchUrl);

    await revoke(page, source);
    await page.clock.fastForward(16_000);
    await expect(card(page).getByRole("heading", { name: "Доступ ограничен" })).toBeVisible();
    await expect(page.getByText(neighbor, { exact: true })).toHaveCount(0);
    await expect(inboxBatch(page, first)).toHaveCount(0);
  } finally { await revoke(page, source); }
});

test("hides private text at the access deadline announced by the API", async ({ page }) => {
  await page.clock.install();
  const { source } = await fixture(page);
  try {
    await page.route(/\/telegram-batches\/[^/?]+\/[^/?]+$/, async (route) => {
      const response = await route.fetch();
      expect(response.headers()["x-second-brain-access-until"]).toBeDefined();
      const now = await page.evaluate(() => Date.now());
      await route.fulfill({ response, headers: { ...response.headers(), "x-second-brain-access-until": new Date(now + 4_000).toISOString() } });
    }, { times: 1 });
    await inboxBatch(page, first).click();
    await expect(page.getByRole("heading", { name: first })).toBeVisible();
    await card(page).getByRole("link", { name: parent, exact: true }).click();
    await expect(card(page).getByText(sourceBody)).toBeVisible();
    await page.clock.fastForward(5_000);
    await expect(card(page).getByRole("heading", { name: "Доступ ограничен" })).toBeVisible();
    await expect(card(page).getByText(sourceBody)).toHaveCount(0);
  } finally { await revoke(page, source); }
});
