import { expect, test } from "@playwright/test";

const path = "/brief/schedule";

test("confirms a daily schedule and reconciles a lost save answer", async ({ page, context }) => {
  await context.route("https://t.me/**", (route) =>
    route.fulfill({ contentType: "text/plain", body: "Synthetic Telegram preview" }));
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=today&day=2026-03-08");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();

  const scheduleLink = page.getByRole("link", { name: "Расписание обзора" });
  await scheduleLink.press("Enter");
  await expect(page.getByRole("heading", { name: "Рассылка выключена" })).toBeVisible();
  await page.getByRole("link", { name: "К привязке Telegram" }).click();
  await page.getByRole("button", { name: "Открыть личного бота" }).click();
  const deepLink = (await page.getByRole("link", { name: "Открыть личного бота" }).getAttribute("href"))!;
  const token = new URL(deepLink).searchParams.get("start");
  const session = await page.request.get("/session");
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const bot = await page.request.post("/testing/personal-bot-update", {
    headers, data: { update_id: 380, message: {
      from: { id: 3202, is_bot: false }, chat: { id: 3203, type: "private" }, text: "/start " + token,
    } },
  });
  expect(bot.status()).toBe(200);
  await page.getByRole("button", { name: "Проверить привязку" }).click();
  await page.getByRole("button", { name: "Подтвердить привязку" }).click();
  await expect(page.getByRole("heading", { name: "Личный чат привязан" })).toBeFocused();
  await page.getByRole("link", { name: "К расписанию" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Рассылка выключена" })).toBeVisible();

  const settings = page.getByRole("button", { name: "Настроить" });
  await settings.press("Enter");
  const clock = page.getByLabel("Время в Москве");
  await expect(clock).toBeFocused();
  await clock.fill("07:35");
  await page.getByRole("button", { name: "Проверить настройку" }).click();
  await expect(page.getByRole("heading", { name: "Проверьте расписание" })).toBeFocused();
  await expect(page.getByText("Следующая проверка")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(clock).toBeFocused();
  await expect(clock).toHaveValue("07:35");
  await page.getByRole("button", { name: "Проверить настройку" }).click();
  await page.getByRole("button", { name: "Отмена" }).press("Enter");
  await expect(settings).toBeFocused();

  await settings.click();
  await clock.fill("00:00");
  await page.getByRole("button", { name: "Проверить настройку" }).click();
  let committed = 0;
  await page.route("**" + path + "/actions", async (route) => {
    const response = await route.fetch();
    committed = response.status();
    await route.abort("connectionreset");
  }, { times: 1 });
  await page.getByRole("button", { name: "Включить рассылку" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Сохранение не подтверждено" })).toBeVisible();
  expect(committed).toBe(201);
  await page.getByRole("button", { name: "Проверить состояние" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Рассылка включена" })).toBeFocused();
  await expect(page.getByText("00:00 · Москва", { exact: true })).toBeVisible();
  await expect(page.locator(".schedule-panel > [role='status']")).toHaveText("Расписание подтверждено.");
  for (const width of [320, 390, 768, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate((large) => { document.documentElement.style.fontSize = large ? "200%" : ""; }, width <= 390);
    const overflow = await page.evaluate(() => ({
      width: document.documentElement.scrollWidth,
      offenders: Array.from(document.querySelectorAll("main *, header *")).filter((node) => {
        const rect = node.getBoundingClientRect();
        return rect.width > 0 && rect.right > innerWidth;
      }).map((node) => node.tagName).slice(0, 10),
    }));
    expect(overflow.width, JSON.stringify(overflow)).toBeLessThanOrEqual(width);
  }

  const upcoming = page.getByRole("region", { name: "Важность ближайшего обзора" });
  const important = upcoming.getByRole("button", { name: "Важно", exact: true });
  const status = upcoming.getByRole("status");
  await page.setViewportSize({ width: 320, height: 900 });
  await page.evaluate(() => { document.documentElement.style.fontSize = "200%"; });
  await expect(important).toBeVisible();
  const schedule = await (await page.request.get(path)).json();
  const comparisonPath = `/brief/comparisons/${schedule.next_report_day}`;
  const openDay = await page.request.post(comparisonPath, { headers, data: { timezone: "Europe/Moscow" } });
  expect(openDay.status()).toBe(409);

  let markResponse = 0;
  await page.route("**" + comparisonPath + "/window", async (route) => {
    const response = await route.fetch();
    markResponse = response.status();
    expect(route.request().postDataJSON()).toEqual({
      important: true, version: schedule.version, due_at: schedule.next_due_at,
    });
    await route.abort("connectionreset");
  }, { times: 1 });
  await important.press("Space");
  const verifyMark = upcoming.getByRole("button", { name: "Проверить отметку" });
  await expect(verifyMark).toBeFocused();
  expect(markResponse).toBe(200);
  await verifyMark.press("Enter");
  await expect(important).toBeFocused();
  await expect(important).toHaveAttribute("aria-pressed", "true");
  await page.reload();
  await expect(important).toHaveAttribute("aria-pressed", "true");
  await expect(status).toHaveText("Отмечена как важная.");

  const preview = await (await page.request.get(path + "?preview_time=00:15")).json();
  const shifted = await page.request.post(path + "/actions", { headers, data: {
    id: crypto.randomUUID(), action: "set_time", expected_version: schedule.version,
    local_time: "00:15", expected_due_at: preview.preview_due_at,
  } });
  expect(shifted.status()).toBe(201);
  await upcoming.getByRole("button", { name: "Неважно" }).press("Enter");
  const updateSchedule = upcoming.getByRole("button", { name: "Обновить расписание" });
  await expect(updateSchedule).toBeFocused();
  await updateSchedule.press("Enter");
  await expect(important).toBeFocused();
  await expect(status).toHaveText("Не отмечена.");
  await expect(upcoming.locator("time")).toHaveAttribute("datetime", preview.preview_due_at);
  await expect(important).toHaveAttribute("aria-pressed", "false");

  const secondWindow = await (await page.request.get(path)).json();
  let releaseResponse!: () => void;
  let confirmCommit!: (status: number) => void;
  const pendingResponse = new Promise<void>((resolve) => { releaseResponse = resolve; });
  const saveCommitted = new Promise<number>((resolve) => { confirmCommit = resolve; });
  await page.route(`**/brief/comparisons/${secondWindow.next_report_day}/window`, async (route) => {
    const response = await route.fetch();
    confirmCommit(response.status());
    await pendingResponse;
    await route.fulfill({ response });
  }, { times: 1 });
  try {
    await important.press("Space");
    expect(await saveCommitted).toBe(200);
    await page.getByRole("button", { name: "Изменить время" }).click();
    await clock.fill("00:30");
    await page.getByRole("button", { name: "Проверить настройку" }).click();
    await page.getByRole("button", { name: "Сохранить время" }).click();
    await expect(page.getByText("00:30 · Москва", { exact: true })).toBeVisible();
  } finally { releaseResponse(); }
  await expect(status).toHaveText("Не отмечена.");
  await expect(important).toHaveAttribute("aria-pressed", "false");

  await page.getByRole("button", { name: "Поставить на паузу" }).click();
  await expect(page.getByRole("heading", { name: "Рассылка на паузе" })).toBeVisible();
  await expect(page.getByText("Следующая проверка")).toHaveCount(0);
  await expect(upcoming).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Рассылка на паузе" })).toBeVisible();
  await page.getByRole("button", { name: "Возобновить", exact: true }).click();
  await page.getByRole("button", { name: "Проверить настройку" }).click();
  let actionId: string | undefined;
  await page.route("**" + path + "/actions", async (route) => {
    actionId = route.request().postDataJSON().id as string;
    await route.abort("connectionreset");
  }, { times: 1 });
  await page.getByRole("button", { name: "Возобновить рассылку" }).click();
  await expect(page.getByRole("heading", { name: "Сохранение не подтверждено" })).toBeVisible();
  await page.getByRole("button", { name: "Проверить состояние" }).click();
  await expect(page.getByRole("heading", { name: "Квитанция не найдена" })).toBeVisible();
  const retried = page.waitForRequest((request) => new URL(request.url()).pathname === path + "/actions"
    && request.method() === "POST");
  await page.getByRole("button", { name: "Повторить сохранение" }).click();
  expect((await retried).postDataJSON().id).toBe(actionId);
  await expect(page.getByRole("heading", { name: "Рассылка включена" })).toBeVisible();
  await expect(important).toBeVisible();
  const resumed = await (await page.request.get(path)).json();
  const paused = await page.request.post(path + "/actions", { headers, data: {
    id: crypto.randomUUID(), action: "pause", expected_version: resumed.version,
  } });
  expect(paused.status()).toBe(201);
  await important.press("Space");
  await expect(updateSchedule).toBeFocused();
  await updateSchedule.press("Enter");
  await expect(page.getByRole("heading", { name: "Рассылка на паузе" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Возобновить", exact: true })).toBeFocused();
  await page.getByRole("link", { name: "К обзору" }).press("Enter");
  await expect(page.getByLabel("День обзора")).toHaveValue("2026-03-08");
  await expect(scheduleLink).toBeFocused();

  const current = await page.request.get("/owner/telegram/connection");
  const link = (await current.json()).link_id;
  const removed = await page.request.delete("/owner/telegram/connection", {
    headers, data: { link_id: link, action: "unlink" },
  });
  expect(removed.status()).toBe(204);
});
