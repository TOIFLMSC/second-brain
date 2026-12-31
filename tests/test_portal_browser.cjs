const {chromium} = require("@playwright/test");
const assert = require("node:assert/strict");
const input = require("node:readline").createInterface({input: process.stdin})[Symbol.asyncIterator]();
const url = "https://owner.example.test/";

async function receive() {
  return JSON.parse((await input.next()).value);
}

async function main() {
  const fixture = await receive();
  const browser = await chromium.launch({
    executablePath: process.env.SECOND_BRAIN_CHROME_PATH,
    args: ["--disable-background-networking"]
  });
  try {
    const context = await browser.newContext({viewport: {width: 375, height: 667}});
    let pending = Promise.resolve();
    const issues = [];
    const initialCookies = [];
    let holdStep;
    await context.route("**/*", async route => {
      const req = route.request();
      if (!req.url().startsWith(url)) return route.abort();
      // Capture headers at dispatch, before the synthetic ASGI queue can serialize requests.
      const headers = await req.allHeaders();
      if (req.url().endsWith("/access/state")) initialCookies.push(headers.cookie || "");
      pending = pending.then(async () => {
        process.stdout.write(JSON.stringify({
          method: req.method(), url: req.url(), headers, body: req.postData() || ""
        }) + "\n");
        const response = await receive();
        if (req.url().endsWith("/access/step") && holdStep) {
          const gate = holdStep;
          holdStep = null;
          gate.arrived();
          await gate.release;
        }
        await route.fulfill(response);
      });
      return pending;
    });
    const page = await context.newPage();
    page.on("pageerror", err => issues.push(err.message));
    page.setDefaultTimeout(8000);
    const click = name => page.getByRole("button", {name, exact: true}).click();
    const wait = name => page.getByText(name, {exact: true}).first().waitFor();
    const pin = page.getByLabel("PIN · 6 цифр");
    const login = page.getByLabel("Логин");
    const submit = async () => {
      await pin.fill(fixture.pin);
      await wait("Экспорт напоминаний");
    };
    async function sizes() {
      for (const width of [320, 375, 390, 768, 820, 1180, 1280, 1920]) {
        await page.setViewportSize({width, height: width < 400 ? 667 : 820});
        assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
      }
    }
    async function submitInBackground(action, next) {
      let release;
      const arrived = new Promise(resolve => {
        holdStep = {arrived: resolve, release: new Promise(done => { release = done; })};
      });
      let timer;
      try {
        await action();
        await Promise.race([arrived, new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("Timed out waiting for /access/step")), 8000);
        })]);
        await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
        assert(await page.locator("main").isHidden());
        assert.deepEqual(await page.locator("input").evaluateAll(fields => fields.map(f => f.value)),
          Array(await page.locator("input").count()).fill(""));
      } finally {
        clearTimeout(timer);
        holdStep = null;
        release();
      }
      await page.locator("h1").filter({hasText: next}).waitFor({state: "attached"});
      assert(await page.locator("main").isHidden());
      await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true})));
      await wait(next);
    }
    const tab = await context.newPage();
    await Promise.all([page.goto(url), tab.goto(url)]);
    await Promise.all([login.waitFor(), tab.getByLabel("Логин").waitFor()]);
    assert.equal(initialCookies.length, 2);
    assert.equal(initialCookies[0], "");
    assert(initialCookies[1].includes("__Host-sb-attempt="));
    await tab.getByLabel("Логин").fill(fixture.login);
    await tab.getByLabel("Пароль").fill(fixture.password);
    await tab.getByRole("button", {name: "Войти"}).click();
    await tab.getByText("Подтверждение входа").waitFor();
    await tab.close();
    await login.fill(fixture.login);
    await page.getByLabel("Пароль").fill(fixture.password);
    await sizes();
    assert.equal(await page.locator("input").count(), 2);
    await submitInBackground(() => page.getByLabel("Пароль").press("Enter"), "Подтверждение входа");
    assert.equal(await page.locator("input").count(), 1);
    assert.equal(await page.getByLabel("Пароль").count(), 0);
    await sizes();
    await click("Использовать резервный код");
    await click("Использовать Google Authenticator");
    await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    assert(await page.locator("main").isHidden());
    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true})));
    await wait("Подтверждение входа");
    assert.equal(await page.getByLabel("Логин").count(), 0);
    await click("Использовать резервный код");
    await page.getByLabel("Резервный код").fill(fixture.codes[0]);
    await submitInBackground(() => click("Продолжить"), "Разблокировка");
    assert.equal(await page.locator("input").count(), 1);
    assert.equal(await pin.getAttribute("type"), "password");
    assert(!(await context.cookies()).some(item => item.name === "__Host-sb-web"));
    await sizes();
    await pin.fill("0000000");
    await pin.press("Enter");
    assert.equal(await pin.inputValue(), "0000000");
    await pin.fill("00000");
    await pin.press("Enter");
    assert.equal(await pin.inputValue(), "00000");
    await pin.press("0");
    await wait("Проверьте PIN и повторите.");
    await pin.fill(fixture.pin);
    await page.getByRole("alert").filter({hasText: "Слишком много попыток"}).waitFor();
    await page.waitForTimeout(1100);
    await submit();
    await sizes();
    assert.equal(await page.locator("img").count(), 0);
    await wait("<img src=x>");
    await click("Решения");
    await wait("Пока нет доступных записей.");
    await click("Проекты");
    await wait("Экспорт напоминаний");
    await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    assert.equal(await page.locator("main").textContent(), "");
    await page.evaluate(() => {
      window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
      window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
    });
    await wait("Экспорт напоминаний");
    await click("Заблокировать");
    await wait("Разблокировка");
    assert.equal(await page.locator("input").count(), 1);
    await submit();
    await page.reload();
    await wait("Разблокировка");
    await submit();
    await click("Устройства");
    await wait("Этот браузер");
    await page.route("**/access/logout", route => route.abort("internetdisconnected"), {times: 1});
    await click("Выйти");
    await wait("Выход не подтверждён");
    assert.equal((await context.cookies()).filter(item => item.name === "__Host-sb-web").length, 1);
    await page.route("**/access/logout", route => route.fulfill({status: 401}), {times: 1});
    await click("Повторить выход");
    await wait("Выход не подтверждён");
    assert.equal((await context.cookies()).filter(item => item.name === "__Host-sb-web").length, 1);
    await click("Повторить выход");
    await wait("Вход");
    assert.equal((await context.cookies()).filter(item => item.name === "__Host-sb-web").length, 0);
    assert.deepEqual(issues, []);
    console.error("Browser verification passed");
  } finally {
    await browser.close();
  }
}

main().then(() => process.exit(0), error => {
  console.error(error.message);
  process.exit(1);
});
