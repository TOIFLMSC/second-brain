import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";

test("research settings, merged findings and independent owner decisions", async ({ page }) => {
  await page.goto("/?view=research");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByText(/Исследований пока нет/)).toBeVisible();
  await page.getByRole("link", { name: "Настройки", exact: true }).press("Enter");
  const size = page.getByLabel("Проектов в партии");
  await expect(size).toHaveValue("10");
  await size.fill("8");
  await page.getByLabel("Отбор проектов").selectOption("sol-medium");
  await page.getByLabel("Глубокий разбор").selectOption("astra-high");
  await page.getByLabel("Второе мнение").selectOption("on");
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await expect(page.getByText("Настройки сохранены.")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Второе мнение")).toHaveValue("on");
  await expect(size).toHaveValue("8");
  await expect(page.getByLabel("Отбор проектов")).toHaveValue("sol-medium");
  await expect(page.getByLabel("Глубокий разбор")).toHaveValue("astra-high");
  const { csrf_token } = await (await page.request.get("/session")).json();
  const headers = { "X-CSRF-Token": csrf_token };
  const post = async (url: string, data?: unknown) => {
    const res = await page.request.post(url, { headers, data });
    expect(res.ok(), await res.text()).toBeTruthy();
    return res;
  };
  const { source_ids: [source] } = await (await post("/sources/catalog/registrations", {
    request_id: randomUUID(), sources: [{ peer_id: "8530", peer_kind: "supergroup", username: null, topic_id: "22" }],
  })).json();
  const { id } = await (await post("/projects", { name: "Атлас", question: "Как ускорить поиск?" })).json();
  await post("/projects/" + id + "/confirm");
  // Keep the shared workspace clean even when a browser assertion fails.
  let revoked = false;
  try {
  await post("/testing/research/" + source + "/" + id);
  await page.getByRole("link", { name: "К исследованиям" }).click();
  await expect(page.getByRole("tab", { name: "Атлас, на ревью 1, перспективных идей 0" })).toBeVisible();
  await page.getByRole("button", { name: /Общий поток/ }).click();
  await expect(page.getByRole("dialog", { name: "Общий поток" })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByLabel("Поиск в исследованиях").fill("холодный");
  await page.getByRole("button", { name: "Найти" }).click();
  const entry = page.locator(".research .item");
  await expect(entry).toHaveCount(1);
  await expect(entry).toContainText("Материалов 2");
  await entry.press("Enter");
  await expect(page.locator("#detail-title")).toHaveText("Сравнить холодный запуск");
  await expect(page.getByText("Почему сейчас.", { exact: true })).toBeVisible();
  await expect(page.getByText(/Повторный запрос уже измерен/)).toBeVisible();
  await expect(page.locator("#detail-title")).toBeFocused();
  await expect(page.getByRole("heading", { name: "Мнение Dot" })).toHaveCount(0);
  await page.route(/\/research\?id=/, async route => {
    const response = await route.fetch();
    const data = await response.json();
    data.detail.dot_review = {
      recommendation: "defer", reviewed_at: "2026-12-22T09:00:00Z", needs_codex: true,
      explanation: "Сначала измерим существующую задержку.", next_step: "Сравнить две контрольные выборки.",
      expected_effect: "Разделить причины задержки.", evidence: ["Синтетическая запись исследования"],
    };
    await route.fulfill({ response, json: data });
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Мнение Dot" })).toBeVisible();
  await expect(page.getByText("Предлагает вернуться позже")).toBeVisible();
  await expect(page.getByText("Сравнить две контрольные выборки.")).toBeVisible();
  const detailId = new URL(page.url()).searchParams.get("id");
  expect((await (await page.request.get("/research?id=" + detailId)).json()).detail.state).toBe("open");
  await page.setViewportSize({ width: 375, height: 810 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.unroute(/\/research\?id=/);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Мнение Dot" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: /Telegram · № 18/ })).toHaveAttribute("href", "https://t.me/c/8530/22/18");
  await page.getByRole("link", { name: "Настройки", exact: true }).click();
  await page.getByRole("link", { name: "К исследованиям" }).click();
  await expect(page.locator("#detail-title")).toBeFocused();
  const codex = page.getByRole("link", { name: /Продолжить в Codex/ }).first();
  await expect(codex).toHaveAttribute("href", /^codex:\/\/threads\/[0-9a-f-]{36}$/);
  await codex.evaluate(a => a.addEventListener("click", event => { event.preventDefault(); a.id = "opened"; }, { once: true }));
  await codex.press("Enter");
  await expect(codex).toHaveId("opened");
  await expect(page.locator(".reading-ticket details")).toHaveCount(0);
  await expect(page.locator("aside .original-entry p")).toHaveText("Замерить задержку при первом запросе.");
  await expect(page.locator(".chat-bar small")).toContainText("Тема № 22");
  await expect(page.locator(".chat-stamp")).toHaveAccessibleName(/Telegram · № 18 · \d{2}:\d{2}/);
  await expect(page.getByRole("link", { name: "Открыть в Telegram" })).toHaveAttribute("href", "https://t.me/c/8530/22/18");
  await expect(page.getByText("Пока есть только план проверки.")).toBeVisible();
  await expect(page.getByText(/Astra Medium → Sol High/)).toHaveCount(2);
  for (const width of [320, 375, 768, 1024, 1280, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), String(width)).toBe(true);
    await expect(page.locator("#detail-title")).toBeVisible();
  }
  await page.setViewportSize({ width: 1280, height: 950 });
  await expect(page.getByText(/Ход исследования/)).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: test.info().outputPath("research-reader.png"), fullPage: true });
  await expect(page.getByText("Сравнить первый запрос с повторным.").first()).toBeVisible();
  // A real browser-decoded video, generated locally with no Telegram credentials.
  const clip = await page.evaluate(async () => {
    const canvas = document.createElement("canvas");
    canvas.width = 480; canvas.height = 270;
    const g = canvas.getContext("2d")!;
    function draw(t: number) {
      const sky = g.createLinearGradient(0, 0, 0, 270);
      sky.addColorStop(0, "#72bfda"); sky.addColorStop(1, "#ffdeb0");
      g.fillStyle = sky; g.fillRect(0, 0, 480, 270);
      g.fillStyle = "#fff0b4"; g.beginPath(); g.arc(330, 76, 39, 0, Math.PI * 2); g.fill();
      for (const [i, color] of ["#387392", "#206661", "#12443e"].entries()) {
        g.fillStyle = color; g.beginPath(); g.moveTo(0, 270);
        for (let x = 0; x <= 480; x++) g.lineTo(x, 140 + 44 * i + 35 * Math.cos(x / 60 + t / 9 + i * 2));
        g.lineTo(480, 270); g.fill();
      }
    }
    draw(0);
    const poster = canvas.toDataURL();
    const stream = canvas.captureStream(0);
    const track = stream.getVideoTracks()[0] as CanvasCaptureMediaStreamTrack;
    const recorder = new MediaRecorder(stream, { mimeType: "video/webm;codecs=vp8" });
    const result = new Promise<string>(resolve => {
      recorder.ondataavailable = e => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.readAsDataURL(e.data);
      };
    });
    const started = new Promise<void>(resolve => { recorder.onstart = () => resolve(); });
    recorder.start();
    await started;
    for (let i = 0; i < 18; i++) {
      track.requestFrame();
      draw(i);
      await new Promise(r => setTimeout(r, 65));
    }
    recorder.stop();
    const movie = await result;
    track.stop();
    return { movie, poster };
  });
  let broken = false, downloads = 0, nativeGif = false;
  const items = ["avatar", "photo", "video", "gif", "file"].map((kind, i) => ({
    kind, message: i ? i + 17 : 0, asset: i < 4 ? String(i).repeat(32) : null,
    thumbnail: !!i, duration: 1, movie: i === 2 || i === 3, name: i === 4 ? "notes.pdf" : "",
  }));
  items.push({ ...items[0], message: 18, name: "Канал о дизайне" });
  await page.route(/\/research\/[^/]+\/media\?/, async route => {
    const params = new URL(route.request().url()).searchParams;
    if (!params.has("asset")) return route.fulfill({ json: { items } });
    const movie = Number(params.get("asset")![0]) >= 2 && !params.has("thumbnail");
    if (movie) downloads++;
    if (movie && nativeGif) return route.fulfill({ contentType: "image/gif",
      body: Buffer.from("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==", "base64") });
    if (broken && movie) return route.fulfill({ status: 404 });
    const data = movie ? clip.movie : clip.poster;
    await route.fulfill({ contentType: movie ? "video/webm" : "image/png", body: Buffer.from(data.split(",")[1], "base64") });
  });
  await page.route(/\/research\?id=/, async route => {
    const response = await route.fetch(), data = await response.json();
    const event = data.detail.events.at(-1);
    event.source_entries = ["Карта горного маршрута", "Запись пролёта", "Анимация", ""].map((body, i) =>
      ({ ...event.source_entries[0], forwarded: i === 0, message_id: 18 + i, origin: "https://t.me/c/8530/22/" + (18+i), body }));
    await route.fulfill({ response, json: data });
  }, { times: 1 });
  await page.reload();
  const phone = page.locator(".telegram-phone");
  const snapshot = (name: string) => phone.screenshot({ path: test.info().outputPath(name + ".png") });
  const avatar = phone.locator(".chat-avatar");
  await avatar.click();
  await expect(phone.getByAltText("Аватар")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(avatar).toBeFocused();
  await expect(phone.getByText(/notes\.pdf/)).toHaveAttribute("href", /\/21$/);
  await expect(phone.locator(".chat-forward")).toContainText("Канал о дизайне");
  await expect(phone.locator(".chat-forward img")).toBeVisible();
  await snapshot("gallery");
  expect(downloads).toBe(0);
  const photo = phone.getByRole("button", { name: /Фото ·/ });
  await photo.press("Enter");
  await phone.getByRole("button", { name: "Увеличить" }).click();
  await expect(phone.getByRole("button", { name: "Уменьшить" })).toBeVisible();
  await snapshot("zoom");
  const zoomed = phone.locator(".magnified");
  const left = await zoomed.evaluate(el => el.scrollLeft);
  expect(left).toBeGreaterThan(0);
  const bounds = (await zoomed.boundingBox())!;
  await page.mouse.move(bounds.x + 60, bounds.y + 60);
  await page.mouse.down();
  await page.mouse.move(bounds.x + 105, bounds.y + 60);
  await page.mouse.up();
  expect(await zoomed.evaluate(el => el.scrollLeft)).toBeLessThan(left);
  await page.keyboard.press("ArrowRight");
  const video = phone.locator("video");
  await expect.poll(() => video.evaluate(v => v.currentTime)).toBeGreaterThan(0);
  await snapshot("movie");
  await phone.getByRole("button", { name: "Следующее вложение" }).click();
  await expect(phone.getByText("GIF · 3 из 3")).toBeVisible();
  await expect.poll(() => video.evaluate(v => v.loop && v.muted && v.readyState >= 2)).toBeTruthy();
  await snapshot("gif");
  await page.keyboard.press("Escape");
  await expect(photo).toBeFocused();
  broken = true;
  await page.setViewportSize({ width: 320, height: 690 });
  await phone.getByRole("button", { name: /Видео ·/ }).click();
  await expect(phone.getByText("Не удалось открыть вложение")).toBeVisible();
  await snapshot("retry");
  expect(await phone.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  broken = false;
  await phone.getByRole("button", { name: "Повторить" }).click();
  await expect.poll(() => video.evaluate(v => v.readyState)).toBeGreaterThan(1);
  await phone.getByRole("button", { name: "Назад к посту" }).click();
  await expect(phone.locator(".chat-preview")).toHaveCount(3);
  nativeGif = true;
  const prior = downloads;
  Object.assign(items[1], { kind: "gif", movie: false, thumbnail: false, asset: "5".repeat(32) });
  await page.reload();
  const rawGif = phone.getByRole("button", { name: /GIF ·/ });
  await expect(rawGif).toBeVisible();
  expect(downloads).toBe(prior);
  await rawGif.click();
  await expect.poll(() => phone.getByAltText("GIF").evaluate(el => (el as HTMLImageElement).naturalWidth)).toBe(1);
  await page.keyboard.press("Escape");
  await page.unroute(/\/research\/[^/]+\/media\?/);
  await page.setViewportSize({ width: 1280, height: 950 });
  await page.route(/\/research\?id=/, async route => {
    const response = await route.fetch();
    const data = await response.json();
    const entries = data.detail.events.at(-1).source_entries;
    entries[0].forwarded = true;
    entries[0].body = "Подскажите, как ускорить поиск по названию карты?";
    for (let i = 1; i <= 12; i++) {
      entries.push({ ...entries[0], message_id: i + 18, origin: "https://t.me/c/8530/22/" + (i + 18),
        forwarded: false, reply_to: i + 17, reply_origin: entries[i-1].origin,
        body: i === 1 ? "Попробуйте собрать индекс один раз для всех запросов." :
          i === 2 ? "Сравним на одинаковом наборе ключей." : i === 12 ? "" : "Пример " + i + " " + "д".repeat(140),
        has_photo: i === 12, transcript: i === 12 ? "Итоговая таблица" : null });
    }
    await route.fulfill({ response, json: data });
  }, { times: 1 });
  await page.reload();
  const messages = page.getByRole("region", { name: "Сообщения публикации" });
  await expect(messages.locator(".chat-message")).toHaveCount(13);
  await expect(messages.locator(".chat-day")).toHaveCount(1);
  await expect(messages.locator(".chat-forward")).toHaveCount(1);
  await expect(messages.getByText("Ответ на № 18")).toHaveAttribute("href", "https://t.me/c/8530/22/18");
  await page.screenshot({ path: test.info().outputPath("thread.png") });
  expect(await messages.evaluate(el => el.scrollHeight > el.clientHeight)).toBe(true);
  await messages.press("End");
  await expect(messages.getByText("Итоговая таблица")).toBeInViewport();
  await expect(messages.getByText(/Посмотреть фото/)).toHaveAttribute("href", "https://t.me/c/8530/22/30");
  await page.setViewportSize({ width: 320, height: 690 });
  await page.getByRole("button", { name: "К посту ↓" }).press("Enter");
  await expect(page.locator("#research-original")).toBeFocused();
  await expect(messages.locator(".chat-forward")).toBeInViewport();
  expect(await messages.evaluate(el => el.scrollHeight === el.clientHeight && el.scrollWidth <= el.clientWidth)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 950 });
  for (const kind of ["screen", "lookup"]) {
    await page.route(/\/research\?id=/, async route => {
      const response = await route.fetch();
      const data = await response.json();
      const screen = kind === "screen";
      const event = data.detail.events.at(-1);
      const old = data.detail.events[0];
      old.result.title = "Проверить поиск на карте";
      old.brief = { change: "Уточнить подпись", effect: "Различать карты", trial: {
        kind: "screen", scenario: "Предыдущий макет", basis: "Search.tsx",
        rows: [{ before: "План", after: "План", hint: "Архив" }],
      } };
      data.detail.title = screen ? "Различать одноимённые карты в поиске" : "Искать карты по уникальному ключу";
      event.source_entries[0].forwarded = true;
      event.source_entries[0].body = screen
        ? "Проверьте поиск на двух картах с одинаковым названием.\n\nМожно ли отличить их, не открывая каждую по очереди?"
        : "Для серии запросов по уникальному ключу попробуйте собрать индекс один раз. Учтите время его построения.";
      event.source_entries[0].marks = [
        { start: 0, end: 3, kind: "strong" }, { start: 0, end: 3, kind: "link", href: "https://example.org/map" },
      ];
      event.result.check = screen ? "Выбрать карту студии с клавиатуры с первой попытки."
        : "Повторить на выгрузке каталога и сравнить ответы.";
      event.result.uncertainty = "";
      event.brief = {
        change: screen ? "Добавить название проекта под названием карты." : "Построить индекс один раз на всю серию запросов.",
        effect: screen ? "Можно выбрать нужный результат без перехода в карточку." : "Меньше повторных проходов по каталогу.",
        trial: screen ? { kind, scenario: "Поиск по запросу «План»", basis: "Search.tsx",
          rows: ["Кухня", "Студия"].map(hint => ({ before: "План", after: "План", hint })) }
          : { kind, scenario: "Получение карты", basis: "lookup.py",
            measurement: { size: 1024, queries: 256, runs: 9, before_us: 1600, after_us: 250 } },
      };
      await route.fulfill({ response, json: data });
    }, { times: 1 });
    await page.reload();
    await expect(page.locator(".trial-reader > .research-flow:first-child .trial-version")).toHaveCount(2);
    await expect(page.getByText("Проверить поиск на карте")).toBeVisible();
    await expect(page.locator(".original-entry a:has(strong)")).toHaveAttribute("href", "https://example.org/map");
    await expect(page.getByText("Предыдущий макет")).toBeVisible();
    await expect(page.locator(".trial-history .trial-version")).toHaveCount(2);
    await expect(page.getByText(kind === "screen" ? "Студия" : /Ответы совпали/)).toBeVisible();
    await page.screenshot({ path: test.info().outputPath(kind + ".png") });
    await page.setViewportSize({ width: 360, height: 800 });
    expect(await page.locator(".reading-ticket").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.setViewportSize({ width: 1280, height: 950 });
  }
  await page.reload();
  await page.getByRole("button", { name: "Отклонить", exact: true }).click();
  await expect(page.getByLabel("Действие")).toHaveValue("declined");
  await expect(page.getByRole("button", { name: "Сохранить решение" })).toBeEnabled();
  await page.getByRole("button", { name: "Отмена", exact: true }).click();
  await page.getByRole("button", { name: "Отложить", exact: true }).click();
  const save = page.getByRole("button", { name: "Сохранить решение" });
  await expect(save).toBeEnabled();
  await page.getByLabel(/Комментарий/).fill("Ждём карту");
  await page.getByLabel("Когда вернуться к предложению (необязательно)").fill("После загрузки");
  await page.route("**/research/*/decision", route => route.abort("connectionreset"), { times: 1 });
  await save.click();
  await expect(page.getByText(/Не удалось подтвердить запись/)).toBeVisible();
  await expect(page.getByLabel(/Комментарий/)).toHaveValue("Ждём карту");
  await save.click();
  await expect(page.getByText("Решение сохранено.")).toBeVisible();
  await expect(page.locator('[data-lane="deferred"] .item')).toHaveCount(1);
  await expect(page.getByRole("tab", { name: "Атлас, на ревью 0, перспективных идей 0" })).toBeVisible();
  await page.reload();
  await entry.click();
  await expect(page.getByText("Ждём карту").first()).toBeVisible();
  await page.setViewportSize({ width: 320, height: 900 });
  await page.keyboard.press("Escape");
  await expect(entry).toBeFocused();
  await expect(page.getByLabel("Поиск в исследованиях")).toHaveValue("холодный");
  await page.getByRole("button", { name: "Фильтры", exact: true }).click();
  await page.getByRole("combobox", { name: "Решение", exact: true }).selectOption("deferred");
  await page.getByRole("button", { name: "Применить" }).click();
  await expect(page.locator('[data-lane="deferred"] .item')).toBeVisible();
  await entry.click();
  await expect(page.locator("#detail-title")).toBeVisible();
  await page.getByRole("button", { name: "Другие решения" }).click();
  await page.getByRole("combobox", { name: "Действие" }).selectOption("accepted");
  await save.click();
  await expect(page.getByText("Решение сохранено.")).toBeVisible();
  await page.getByRole("button", { name: "Сбросить фильтры" }).click();
  await page.setViewportSize({ width: 1280, height: 950 });
  await expect(page.locator('[data-lane="accepted"] .item')).toBeVisible();
  await entry.dragTo(page.locator('[data-lane="implemented"]'));
  await expect(page.getByLabel("Действие")).toHaveValue("implemented");
  await page.keyboard.press("Escape");
  await expect(page.locator('[data-lane="accepted"] .item')).toBeVisible();
  await entry.click();
  await expect(page.getByText(/История решений · 2/)).toBeVisible();
  await page.getByRole("button", { name: "Отметить реализованным" }).click();
  await expect(page.locator('[data-lane="implemented"] .item')).toBeVisible();
  await page.getByRole("button", { name: "Отменить", exact: true }).click();
  await expect(page.locator('[data-lane="accepted"] .item')).toBeVisible();
  await entry.click();
  await expect(page.getByText(/История решений · 4/)).toBeVisible();
  await post("/sources/" + source + "/revoke");
  revoked = true;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByText("Доступ ограничен")).toBeVisible();
  await expect(page.locator("#detail-title")).toHaveCount(0);
  await page.reload();
  await expect(page.getByText("Доступ ограничен")).toBeVisible();
  await expect(page.getByText("Ждём карту")).toHaveCount(0);
  } finally {
    if (!revoked) await post("/sources/" + source + "/revoke");
  }
});

test("a promising idea can be promoted and undone without a premature badge", async ({ page }) => {
  await page.goto("/?view=research");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page.getByRole("link", { name: "Настройки", exact: true })).toBeVisible();
  const headers = { "X-CSRF-Token": (await (await page.request.get("/session")).json()).csrf_token };
  const post = async (url: string, data?: unknown) => {
    const response = await page.request.post(url, { headers, data });
    expect(response.ok(), await response.text()).toBeTruthy();
    return response;
  };
  const { source_ids: [source] } = await (await post("/sources/catalog/registrations", {
    request_id: randomUUID(), sources: [{ peer_id: "8540", peer_kind: "supergroup", username: null, topic_id: "22" }],
  })).json();
  const { id } = await (await post("/projects", { name: "Линия", question: "Как сохранить ответ?" })).json();
  await post("/projects/" + id + "/confirm");
  const { id: emptyId } = await (await post("/projects", { name: "Альфа", question: "Нет идей?" })).json();
  await post("/projects/" + emptyId + "/confirm");
  await post("/testing/research/" + source + "/" + id + "?prospective=true");
  await page.setViewportSize({ width: 390, height: 810 });
  await page.goto("/?view=research&project=" + id);
  const tab = page.getByRole("tab", { name: "Линия, на ревью 0, перспективных идей 1" });
  await expect(tab).toBeVisible();
  await expect(tab.locator(".project-badge.prospective")).toHaveText("1");
  await expect(tab.locator(".project-badge.review")).toHaveCount(0);
  await expect(page.getByRole("tab").first()).toHaveAttribute("id", "board-" + id);
  const empty = page.getByRole("tab", {name: "Альфа, на ревью 0, перспективных идей 0"});
  await expect(empty.locator(".project-badge")).toHaveCount(0);
  await expect(page.getByLabel("Все проекты").locator("option").first()).toHaveText("Линия · идеи 1");
  const ticket = page.locator('[data-lane="prospective"] .item');
  await expect(ticket).toBeVisible();
  await ticket.press("Enter");
  await expect(page.getByText(/При повторном запуске задача ищет сохранённый ответ/)).toBeVisible();
  await expect(page.getByText(/Неизвестна частота/)).toBeVisible();
  await expect(page.getByText(/При следующем сбое/)).toBeVisible();
  await page.getByRole("button", { name: "Перенести на ревью" }).click();
  const promoted = page.getByRole("tab", { name: "Линия, на ревью 1, перспективных идей 0" });
  await expect(promoted).toBeVisible();
  await expect(promoted.locator(".project-badge.review")).toHaveText("1");
  await expect(promoted.locator(".project-badge.prospective")).toHaveCount(0);
  await page.getByRole("button", { name: "Отменить", exact: true }).click();
  await expect(tab).toBeVisible();
  await expect(tab.locator(".project-badge.prospective")).toHaveText("1");
  await expect(ticket).toBeFocused();
  for (const [button, lane] of [["Отклонить", "declined"], ["Отложить", "deferred"]]) {
    await ticket.press("Enter");
    await page.getByRole("button", {name: button, exact: true}).click();
    await expect(page.getByLabel("Комментарий (необязательно)")).toHaveValue("");
    const save = page.getByRole("button", {name: "Сохранить решение"});
    await expect(save).toBeEnabled();
    await save.click();
    await expect(page.getByRole("tab", {name: "Линия, на ревью 0, перспективных идей 0"})).toBeVisible();
    await expect(page.getByRole("button", {name: "Отменить", exact: true})).toBeVisible();
    const detail = (await (await page.request.get("/research?project=" + id + "&state=" + lane)).json()).detail;
    expect(detail.state).toBe(lane);
    expect(detail.decisions.at(-1).reason).toBe("");
    await page.getByRole("button", {name: "Отменить", exact: true}).click();
    await expect(ticket).toBeFocused();
  }
  await ticket.press("Enter");
  await page.getByRole("link", {name: "Расход исследования №18"}).click();
  await expect(page.getByRole("heading", {name: "Расход исследований"})).toBeVisible();
  await expect(page.getByText("1 из 1 вызовов измерено")).toBeVisible();
  await expect(page.getByText("Сравнение недоступно. Нет двух сопоставимых снимков.")).toBeVisible();
  await page.getByText("Этапы и модели", {exact: true}).press("Enter");
  await expect(page.getByText("gpt-6.2-sol · high")).toBeVisible();
  for (const width of [320, 375, 768, 1280]) {
    await page.setViewportSize({width, height: 810});
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  }
  await page.getByRole("link", {name:"К исследованиям"}).click();
  await expect(page.locator("#detail-title")).toBeVisible();
  await page.getByRole("link", {name:"Настройки", exact:true}).click();
  await page.getByLabel("Вызовов на исследование").fill("25");
  await page.getByLabel("Измеренных токенов на исследование").fill("100000");
  await page.getByRole("button", {name:"Сохранить настройки"}).click();
  await expect(page.getByText("Настройки сохранены.")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Вызовов на исследование")).toHaveValue("25");
  await post("/sources/" + source + "/revoke");
});
