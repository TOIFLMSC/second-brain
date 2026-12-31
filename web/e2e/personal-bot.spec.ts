import { expect, test } from "@playwright/test";

test("links one private chat through Telegram and removes it in Web", async ({ page, context }) => {
  const popupRequests: string[] = [];
  await context.route("https://t.me/**", async (route) => {
    popupRequests.push(route.request().url());
    await route.fulfill({ contentType: "text/plain", body: "Synthetic Telegram preview" });
  });
  await page.goto("/?view=telegram");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Личный чат не привязан" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Telegram", exact: true })).toHaveAttribute("aria-current", "page");
  await page.getByRole("button", { name: "Открыть личного бота" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Запустите бота" })).toBeFocused();
  const href = await page.getByRole("link", { name: "Открыть личного бота" }).getAttribute("href");
  if (!href) throw new Error("Pairing link missing");
  await expect.poll(() => popupRequests).toEqual([href]);
  const token = new URL(href).searchParams.get("start");
  expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);

  const session = await page.request.get("/session");
  const csrf = (await session.json()).csrf_token;
  const secondRequest = await page.request.post("/owner/telegram/connection", { headers: { "X-CSRF-Token": csrf } });
  expect(secondRequest.status()).toBe(201);
  const replacement = new URL((await secondRequest.json()).url).searchParams.get("start");
  expect(replacement).not.toEqual(token);
  await page.getByRole("button", { name: "Проверить привязку" }).click();
  await expect(page.getByRole("link", { name: "Открыть личного бота" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Получить новую ссылку" })).toBeVisible();
  const message = (update_id: number, user: number, chat: number, type: string, key = replacement) => page.request.post(
    "/testing/personal-bot-update", {
      headers: { "X-CSRF-Token": csrf },
      data: { update_id, message: { from: { id: user, is_bot: false }, chat: { id: chat, type }, text: `/start ${key}` } },
    },
  );

  expect(await (await message(500, 3202, -3203, "group")).json()).toEqual({ replies: [] });
  expect(await (await message(499, 3202, 3203, "private", token)).json()).toEqual({ replies: [] });
  await page.getByRole("button", { name: "Проверить привязку" }).click();
  await expect(page.getByRole("status")).toContainText("Бот ещё не получил команду");
  expect(await (await message(501, 3202, 3203, "private")).json()).toEqual({ replies: [3203] });
  expect(await (await message(501, 3202, 3203, "private")).json()).toEqual({ replies: [] });
  await page.getByRole("button", { name: "Проверить привязку" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Бот запущен" })).toBeFocused();
  await page.getByRole("button", { name: "Подтвердить привязку" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Личный чат привязан" })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);

  await page.setViewportSize({ width: 1280, height: 850 });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Личный чат привязан" })).toBeVisible();
  await page.getByRole("button", { name: "Отвязать", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Отвязать личный чат?" })).toBeFocused();
  await page.getByRole("button", { name: "Назад", exact: true }).press("Enter");
  await expect(page.getByRole("button", { name: "Отвязать", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "Отвязать", exact: true }).press("Enter");
  await page.getByRole("button", { name: "Отвязать чат" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Личный чат не привязан" })).toBeFocused();
  expect(await (await message(502, 3202, 3203, "private")).json()).toEqual({ replies: [] });
});
