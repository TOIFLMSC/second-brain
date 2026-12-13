import { expect, test } from "@playwright/test";

test("keeps one uncertain delivery, shows the bot gap, and resolves its card code in Web", async ({ page }) => {
  const session = await page.request.post("/session", { data: { passphrase: "synthetic browser fixture phrase" } });
  expect(session.status()).toBe(201);
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const send = async (path: string, data?: unknown, status = 200) => {
    const response = await page.request.post(path, { headers, data });
    expect(response.status(), await response.text()).toBe(status);
    return response.json();
  };
  const pairing = await send("/owner/telegram/connection", undefined, 201);
  const challenge = new URL(pairing.url).searchParams.get("start");
  await send("/testing/personal-bot-update", { update_id: 601, message: {
    from: { id: 3202, is_bot: false }, chat: { id: 3203, type: "private" }, text: `/start ${challenge}`,
  } });
  await send("/owner/telegram/connection/confirm", { link_id: pairing.link_id });
  const project = await send("/projects", {
    name: "Доставка напоминаний", question: "Сохраняются ли исключённые даты?", constraints: [],
  }, 201);
  await send(`/projects/${project.id}/confirm`, undefined, 201);
  const sourceGrant = await send("/testing/personal-delivery-source");
  const source = await send("/captures", {
    ...sourceGrant, project_id: project.id, external_key: "synthetic-delivery", delivery_key: crypto.randomUUID(),
    source_order: 1, occurred_at: new Date().toISOString(), origin: "https://example.test/reminder-delivery",
    operation: "analyze", owner_selected: true, note: "Два пропуска сохранились при переносе.",
  }, 201);
  const title = "Сохранение пропусков при импорте";
  const idea = await send("/testing/proposals", {
    capture_id: source.capture_id, project_id: project.id, title,
    summary: "Проверить пропуски на двух часовых поясах.", next_step: "Сравнить два экспорта.",
  }, 201);
  const draft = { recipient_id: 3202, proposal_id: idea.proposal_id, version: 1 };
  const queued = await send("/owner/telegram/deliveries", draft, 202);
  expect(queued.state).toBe("queued");
  const attempt = await send("/testing/personal-card-lost-ack");
  expect(attempt.messages).toHaveLength(1);
  expect(attempt.messages[0]).toContain(title);
  const code = String(attempt.messages[0]).match(/SB-[0-9A-F]{12}/)?.[0];
  if (!code) throw new Error("Synthetic card did not carry a code");
  expect((await send("/testing/personal-card-lost-ack")).messages).toEqual([]);
  expect(await send("/owner/telegram/deliveries", draft, 202)).toMatchObject({ id: queued.id, state: "unknown" });
  const before = (await (await page.request.get("/owner/telegram/delivery-status")).json()).source_checked_at;
  expect(before).toBeTruthy();
  await send("/testing/personal-bot-gap");
  const after = await (await page.request.get("/owner/telegram/delivery-status")).json();
  expect(after.source_checked_at).toBe(before);
  await page.goto("/?view=telegram");
  await expect(page.getByText(/Доставка неизвестна/)).toBeVisible();
  await expect(page.getByText(/26 часов.*Часть входящих действий/)).toBeVisible();
  await expect(page.getByText(/Последняя проверка/)).toBeVisible();
  await expect(page.getByRole("button", { name: /Повторить отправку/ })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  await page.setViewportSize({ width: 1280, height: 850 });
  await page.getByRole("link", { name: "Открыть редакцию в Web" }).click();
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("version")).toBe("1");

  await page.getByRole("link", { name: "Решения", exact: true }).click();
  const lookup = page.getByLabel("Причина решения или код");
  await lookup.fill(code.toLowerCase());
  await lookup.press("Enter");
  await expect(page.getByRole("heading", { name: "Найдена 1 запись" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: title })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#detail-title")).toBeFocused();
  await page.getByRole("link", { name: "К результатам поиска" }).click();
  await expect(page.getByRole("link", { name: title })).toBeFocused();
  await expect(lookup).toHaveValue(code.toLowerCase());
});
