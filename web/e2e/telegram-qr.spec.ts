import { expect, test } from "@playwright/test";

test("connects Telegram by QR and waits for the reader before returning to the catalog", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/?view=source-kind");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.locator("#choose-telegram")).toBeVisible();
  const { csrf_token } = await (await page.request.get("/session")).json();
  async function simulate(state: string) {
    const response = await page.request.post("/testing/telegram-qr", { headers: { "X-CSRF-Token": csrf_token }, data: { state } });
    expect(response.status(), await response.text()).toBe(200);
  }
  await simulate("missing");
  await page.locator("#choose-telegram").press("Enter");
  await page.evaluate(() => { document.documentElement.style.fontSize = "32px"; });
  const open = page.getByRole("button", { name: "Подключить Telegram по QR" });
  const search = page.getByRole("searchbox", { name: "Поиск по названию" });
  await search.fill("учебные");
  await open.press("Enter");
  const code = page.getByRole("img", { name: "QR-код для входа в Telegram" });
  await expect(code).toBeVisible();
  await expect(page.getByRole("heading", { name: "Подключить Telegram", exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);

  const cancelled = page.waitForResponse((response) => response.url().includes("/owner/telegram/qr-login/")
    && response.request().method() === "DELETE" && response.ok());
  await page.keyboard.press("Escape");
  expect((await (await cancelled).json()).state).toBe("cancelled");
  await expect(open).toBeFocused();
  await expect(code).toHaveCount(0);
  await open.press("Enter");
  await expect(code).toBeVisible();
  const hidden = page.waitForResponse((response) => response.url().includes("/owner/telegram/qr-login/")
    && response.request().method() === "DELETE" && response.ok());
  await page.evaluate(() => { window.dispatchEvent(new PageTransitionEvent("pagehide")); });
  expect((await (await hidden).json()).state).toBe("cancelled");
  await expect(page.getByText("Вход отменён.")).toBeVisible();
  await page.getByRole("button", { name: "Запросить новый QR" }).click();
  await expect(code).toBeVisible();
  const before = await code.getAttribute("src");
  await simulate("refresh");
  await expect(page.getByText("Обновляем QR…")).toBeVisible();
  await expect(code).toHaveCount(0);
  await simulate("refresh_ready");
  await expect(code).toBeVisible();
  expect(await code.getAttribute("src")).not.toBe(before);

  await simulate("scan");
  const password = page.getByLabel("Пароль двухэтапной проверки");
  await expect(password).toBeFocused();
  await expect(code).toHaveCount(0);
  await password.fill("wrong fixture");
  await password.press("Enter");
  await expect(page.getByRole("alert")).toContainText("Пароль не подошёл");
  await expect(password).toHaveValue("");
  await password.fill("fixture two-step code");
  await password.press("Enter");
  await expect(page.getByText("Сессия сохранена. Подключаем каталог…")).toBeVisible();
  await expect(page.getByRole("button", { name: "Открыть каталог" })).toHaveCount(0);
  await simulate("ready");
  await page.getByRole("button", { name: "Открыть каталог" }).click();
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("учебные");
  await expect(page.getByRole("button", { name: /^Учебные новости ИИ/ })).toBeVisible();
  await expect(code).toHaveCount(0);
});
