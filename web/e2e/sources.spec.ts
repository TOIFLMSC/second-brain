import { expect, test } from "@playwright/test";
import { randomUUID } from "node:crypto";

test("registers, reconciles and replaces Telegram scopes under their own permissions", async ({ page }) => {
  await page.goto("/?view=sources");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Источники", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Добавить источник" }).click();
  await page.getByRole("link", { name: "Telegram", exact: true }).last().click();
  await page.getByRole("button", { name: "Ввести адрес" }).click();
  const address = page.getByLabel("Публичный адрес Telegram");
  await address.fill("https://t.me/+example");
  await address.press("Enter");
  await expect(page.getByRole("alert")).toContainText("Ссылка по приглашению не подходит");
  await expect(address).toBeFocused();
  await address.fill("@fixture_browser_editorial");
  await address.press("Enter");
  await expect(page.getByRole("heading", { name: "Учебная редакция" })).toBeFocused();
  await address.fill("@other_fixture");
  await expect(page.getByRole("button", { name: "Сохранить источник" })).toHaveCount(0);
  await address.fill("@fixture_browser_editorial");
  await address.press("Enter");
  await page.getByRole("radio", { name: "Редакционный канал" }).check();
  await page.getByRole("button", { name: "Сохранить источник" }).click();
  const card = page.locator("article.source-card");
  await expect(card).toContainText("ID 522");
  await expect(card).toContainText("Нет допуска");
  await expect(card).toContainText("Ещё не проверен");
  await expect(page.getByRole("button", { name: "Проверить охват" })).toBeDisabled();
  await page.getByRole("link", { name: "К источникам" }).click();

  const collection = page.getByRole("link", { name: /Учебная подборка/ });
  await collection.focus();
  await collection.press("Enter");
  await expect(card.getByRole("heading", { name: "Учебная подборка" })).toBeFocused();
  await expect(card).toContainText("Подтверждён до позиции 12");
  await expect(card).toContainText("Пропуск после позиции 12 до 14");
  await expect(collection).toBeHidden();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  await page.getByRole("button", { name: "Проверить охват" }).click();
  await expect(card).toContainText("Подтверждён до позиции 14");
  await expect(card).not.toContainText("Пропуск после позиции");
  await page.getByRole("button", { name: "Предпросмотр" }).click();
  await expect(card.getByRole("link", { name: "https://t.me/fixture_browser_forum/21" })).toBeVisible();
  await expect(card).not.toContainText("Вымышленный текст для источника");

  await page.getByText("Управление источником", { exact: true }).click();
  const edit = page.getByRole("button", { name: "Изменить тему и авторов" });
  await edit.click();
  await expect(page.getByLabel("Тема", { exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(edit).toBeFocused();
  await edit.click();
  await page.getByLabel("Тема", { exact: true }).selectOption("42");
  await page.getByLabel("Ирина Соколова").check();
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await expect(card).toContainText("Для новой области нужен допуск");
  await expect(card).toContainText("ID 42");
  await expect(card).toContainText("Ещё не проверен");
  await expect(card.getByRole("button", { name: "Предпросмотр" })).toHaveCount(0);
  await page.reload();
  await expect(card).toContainText("Нет допуска");
  await expect(card).toContainText("1 доп.");
  await expect(card.getByRole("button", { name: "Проверить охват" })).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(collection).toBeFocused();

  await page.setViewportSize({ width: 1280, height: 900 });
  const feed = page.getByRole("link", { name: /Учебная открытая лента/ });
  await feed.click();
  await expect(feed).toBeVisible();
  await expect(card).toContainText("ID 523");
  await page.getByText("Управление источником", { exact: true }).click();
  await page.getByRole("button", { name: "Пауза", exact: true }).click();
  await expect(card).toContainText("На паузе");
  await expect(card).toContainText("Подтверждён до позиции 12");
  await page.getByRole("button", { name: "Проверить доступ" }).click();
  await expect(card).toContainText("Адрес ведёт к другому источнику");
  await expect(card).toContainText("ID 523");
  await expect(card.getByRole("button", { name: "Предпросмотр" })).toHaveCount(0);
  await expect(card.getByRole("button", { name: "Продолжить приём" })).toHaveCount(0);
  await page.getByRole("button", { name: "Отозвать допуск", exact: true }).click();
  await page.getByRole("button", { name: "Подтвердить отзыв" }).click();
  await expect(card).toContainText("Допуск отозван");
  const id = new URL(page.url()).searchParams.get("id");
  const denied = await page.request.get(`/sources/${id}/preview`);
  expect(denied.status()).toBe(404);
  await page.reload();
  await expect(card).toContainText("Допуск отозван");
  await expect(card.getByRole("button", { name: "Предпросмотр" })).toHaveCount(0);
});

test("closed topic reads its exact scope without asking for authors and confirms revocation", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=sources");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Источники", exact: true })).toBeVisible();
  const { csrf_token } = await (await page.request.get("/session")).json();
  const registration = await page.request.post("/sources/catalog/registrations", {
    headers: { "X-CSRF-Token": csrf_token },
    data: { request_id: randomUUID(), sources: [{ peer_id: "525", peer_kind: "supergroup", username: null, topic_id: "22" }] },
  });
  expect(registration.status(), await registration.text()).toBe(201);
  await page.reload();
  const link = page.getByRole("link", { name: /Учебный закрытый форум.*Тема ID 22/ });
  await link.click();
  const card = page.locator("article.source-card");
  const status = card.locator("dd[role=status]");
  await expect(status).toHaveText("Чтение по запросу");
  await expect(card.getByRole("button", { name: "Проверить охват" })).toHaveCount(0);
  await expect(card).not.toContainText("@null");
  let requests = 0;
  await page.route("**/sources/catalog/private-history/*", async (route) => {
    expect(route.request().postDataJSON()).toEqual({ generation: 1 });
    requests++;
    if (requests === 1) {
      await route.fulfill({ status: 503, json: { detail: { code: "telegram_reader_unavailable" } } });
      return;
    }
    await route.fulfill({ json: { items: [{
      id: 64, occurred_at: "2026-12-13T12:15:00Z", origin: "https://t.me/c/525/22/64",
      body: "Текст учебного реплая", forwarded: true, reply_to: 23, reply_origin: "https://t.me/c/525/22/23",
    }] } });
  });
  await card.getByRole("button", { name: "Прочитать последние сообщения" }).click();
  const retry = card.getByRole("button", { name: "Повторить", exact: true });
  await expect(retry).toBeFocused();
  await retry.press("Enter");
  await expect(card.getByRole("heading", { name: "Последние сообщения" })).toBeFocused();
  await expect(card.getByText("Текст учебного реплая")).toBeVisible();
  await expect(card.getByRole("link", { name: "Ответ на сообщение 23" })).toHaveAttribute("href", "https://t.me/c/525/22/23");
  await page.evaluate(() => { document.documentElement.style.fontSize = "32px"; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);

  const management = card.getByText("Управление источником", { exact: true });
  await management.click();
  await expect(card.getByRole("button", { name: "Проверить доступ" })).toHaveCount(0);
  await expect(card.getByRole("button", { name: "Изменить тему и авторов" })).toHaveCount(0);
  const revoke = card.getByRole("button", { name: "Отозвать подключение", exact: true });
  const cancel = card.getByRole("button", { name: "Отмена", exact: true });
  const confirm = card.getByRole("button", { name: "Подтвердить отзыв" });
  await revoke.press("Enter");
  await expect(cancel).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(revoke).toBeFocused();
  await expect(card.getByText("Текст учебного реплая")).toBeVisible();
  await revoke.click();
  await management.click();
  await expect(confirm).toHaveCount(0);
  await expect(management).toBeFocused();
  await management.click();
  await revoke.click();
  await page.route("**/sources/*/revoke", (route) => route.abort(), { times: 1 });
  await confirm.click();
  await expect(card).toContainText("Не удалось отозвать подключение. Повторите попытку.");
  await confirm.click();
  await expect(status).toHaveText("Подключение отозвано");
  await expect(card.getByText("Текст учебного реплая")).toHaveCount(0);
  await expect(status).toBeFocused();
  await card.getByRole("link", { name: "К источникам" }).click();
  await expect(link).toBeFocused();
});
