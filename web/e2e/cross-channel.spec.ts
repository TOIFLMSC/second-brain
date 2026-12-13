import { expect, test } from "@playwright/test";

test("shares Telegram captures and exact decision receipts with Web", async ({ page }) => {
  const session = await page.request.post("/session", { data: { passphrase: "synthetic browser fixture phrase" } });
  expect(session.status()).toBe(201);
  const headers = { "X-CSRF-Token": (await session.json()).csrf_token };
  const post = async (path: string, data?: unknown, expected = 200) => {
    const response = await page.request.post(path, { headers, data });
    expect(response.status(), await response.text()).toBe(expected);
    return response.json();
  };
  const user = { id: 3202, is_bot: false };
  const chat = { id: 3203, type: "private" };
  const pairing = await post("/owner/telegram/connection", undefined, 201);
  const challenge = new URL(pairing.url).searchParams.get("start");
  await post("/testing/personal-bot-update", { update_id: 810, message: {
    from: user, chat, text: `/start ${challenge}`,
  } });
  await post("/owner/telegram/connection/confirm", { link_id: pairing.link_id });
  const project = await post("/projects", {
    name: "Совместное решение", question: "Переносятся ли исключения?", constraints: ["Проверить два часовых пояса"],
  }, 201);
  await post(`/projects/${project.id}/confirm`, undefined, 201);
  const { source_id, policy_ref, reused } = await post("/testing/personal-delivery-source?reuse=true");
  const capture = await post("/captures", {
    source_id, policy_ref, project_id: project.id, external_key: "synthetic-cross-channel", delivery_key: crypto.randomUUID(),
    source_order: 1, occurred_at: new Date().toISOString(), origin: "https://example.test/decision-delivery",
    operation: "analyze", owner_selected: true, note: "Два исключения сохранились в первом опыте.",
  }, 201);
  const title = "Исключения при переносе повторяющихся записей";
  const proposal = await post("/testing/proposals", {
    capture_id: capture.capture_id, project_id: project.id, title,
    summary: "Проверить экспорт исключений при смене часового пояса.", next_step: "Сравнить два экспорта.",
  }, 201);
  await post("/owner/telegram/deliveries", { recipient_id: user.id, proposal_id: proposal.proposal_id, version: 1 }, 202);

  let updateId = 810;
  const run = (payload?: unknown) => post("/testing/personal-buttons", { updates: payload ? [payload] : [] });
  type TelegramMessage = { message_id: number; text: string; reply_markup: {
    inline_keyboard?: { text: string; callback_data: string }[][]; force_reply?: boolean;
  } | null };
  const [card]: TelegramMessage[] = (await run()).messages;
  expect(card.text).toContain(title);
  const callback = (message: TelegramMessage, label: string) => {
    const entry = message.reply_markup?.inline_keyboard?.flat().find((button) => button.text === label);
    if (!entry) throw new Error(`Missing Telegram button ${label}`);
    const id = ++updateId;
    return { update_id: id, callback_query: { id: `synthetic-callback-${id}`, from: user, data: entry.callback_data, message } };
  };
  const basis = await run(callback(card, "Посмотреть основание"));
  expect(basis.callbacks).toHaveLength(1);
  expect(basis.messages[0].text).toContain("Два исключения сохранились");
  const [menu]: TelegramMessage[] = (await run(callback(card, "Ещё"))).messages;
  const [intake]: TelegramMessage[] = (await run(callback(menu, "Ответить боту"))).messages;
  expect(intake.reply_markup?.force_reply).toBe(true);
  const note = "Стоит ли повторить проверку с двумя часовыми поясами?";
  const incoming = {
    update_id: ++updateId,
    message: { message_id: 50120, from: user, chat, reply_to_message: intake, text: note },
  };
  expect((await run({
    ...incoming, update_id: ++updateId,
    message: { ...incoming.message, message_id: 50121, forward_origin: { type: "hidden_user" } },
  })).messages).toEqual([]);
  const [received]: TelegramMessage[] = (await run(incoming)).messages;
  expect(received.text).toContain("Вопрос из Telegram");
  expect(received.text).not.toContain(note);
  expect((await run({ ...incoming, update_id: ++updateId })).messages[0].text).toBe(received.text);

  await page.goto(`/?view=inbox&project=${project.id}`);
  const capturedNote = page.getByRole("link", { name: /Вопрос из Telegram/ });
  await expect(capturedNote).toHaveCount(1);
  await capturedNote.click();
  await expect(page.getByText(note, { exact: true })).toBeVisible();
  await expect(page.getByText("Ожидает обработки", { exact: true }).last()).toBeVisible();
  expect(received.text).toContain(new URL(page.url()).searchParams.get("id"));

  const caption = "Сверить расхождения после импорта.";
  const photo = {
    update_id: ++updateId, message: {
      message_id: 50150, from: user, chat, reply_to_message: intake, caption,
      photo: [{ file_id: "synthetic-browser-image", file_unique_id: "synthetic-browser-image-id", width: 240, height: 160 }],
    },
  };
  const scanned = await run(photo);
  expect(scanned.file_requests).toEqual(["/synthetic/getFile", "/synthetic/photos/browser-fixture.png"]);
  expect(scanned.messages[0].text).toContain("Распознаём текст");
  const receipt = scanned.messages[1].text;
  expect(receipt).toContain("Снимок принят");
  expect(receipt).toContain("Текст распознан");
  expect(receipt).not.toContain(caption);
  const replayed = await run({ ...photo, update_id: ++updateId });
  expect(replayed.file_requests).toEqual([]);
  expect(replayed.messages.map((message: TelegramMessage) => message.text)).toEqual([receipt]);
  await page.goto(`/?view=inbox&project=${project.id}`);
  const photoLink = page.getByRole("link", { name: /Снимок из Telegram/ });
  await expect(photoLink).toHaveCount(1);
  await photoLink.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("article", { name: "Снимок из Telegram" })).toBeFocused();
  const photoId = new URL(page.url()).searchParams.get("id");
  expect(receipt).toContain(photoId);
  const [lines] = await (await page.request.get(`/captures/${photoId}/ocr`)).json();
  expect(lines.lines[1].state).toBe("needs_review");
  await expect(page.getByText(caption, { exact: true })).toBeVisible();
  await expect(page.getByText(lines.lines[1].text, { exact: true })).toBeVisible();
  await expect(page.getByText("Нужно проверить", { exact: true })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "К входящим", exact: true })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(photoLink).toBeFocused();

  const started = await run(callback(card, "Отклонить"));
  const causePrompt = started.messages.find((message: TelegramMessage) => message.reply_markup?.force_reply);
  expect(causePrompt.text).toBe("Почему отклоняете предложение?");
  const reply = (prompt: TelegramMessage, text: string) => {
    const id = ++updateId;
    return run({ update_id: id, message: { message_id: 50_200 + id, from: user, chat, reply_to_message: prompt, text } });
  };
  const condition = await reply(causePrompt, "Причина из Telegram");
  const conditionPrompt = condition.messages.find((message: TelegramMessage) => message.reply_markup?.force_reply);
  expect(conditionPrompt.text).toBe("Когда вернуться к предложению?");
  const review = await reply(conditionPrompt, "После проверки исключений");
  const reviewMessage: TelegramMessage = review.messages.at(-1);
  expect(reviewMessage.text).toContain("Причина из Telegram");

  await page.goto(`/?view=idea&id=${proposal.idea_id}&version=1`);
  await page.getByRole("button", { name: "Отклонить предложение" }).click();
  await page.getByLabel("Причина", { exact: true }).fill("Причина из Web");
  await page.getByLabel("Когда вернуться к предложению").fill("После сравнения экспортов");
  const decisionResponse = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/decisions");
  const [botResult] = await Promise.all([
    run(callback(reviewMessage, "Сохранить отказ")), page.getByRole("button", { name: "Сохранить отказ" }).click(),
  ]);
  const webReceipt = await (await decisionResponse).json();
  expect(botResult.messages.map((message: TelegramMessage) => message.text).join("\n")).toContain(webReceipt.id);
  expect(botResult.messages.map((message: TelegramMessage) => message.text).join("\n")).toContain(webReceipt.reason);
  await expect(page.getByText(webReceipt.reason, { exact: true })).toBeVisible();
  const repeated = await run(callback(reviewMessage, "Сохранить отказ"));
  expect(repeated.messages.map((message: TelegramMessage) => message.text).join("\n")).toContain(webReceipt.id);
  expect((await (await page.request.get("/decisions")).json()).filter((row: { idea_id: string }) => row.idea_id === proposal.idea_id))
    .toEqual([webReceipt]);

  const earlierSource = await post("/captures", {
    source_id, policy_ref, project_id: project.id, external_key: "synthetic-cross-channel-history", delivery_key: crypto.randomUUID(),
    source_order: 1, occurred_at: new Date().toISOString(), origin: "https://example.test/decision-history",
    operation: "analyze", owner_selected: true, note: "Во втором опыте исключения изменились после экспорта.",
  }, 201);
  const earlierTitle = "Сравнение исключений после экспорта";
  const related = await post("/testing/proposals", {
    capture_id: earlierSource.capture_id, project_id: project.id, title: earlierTitle,
    summary: "Сравнить экспорт в двух форматах.", next_step: "Разобрать расхождения.",
  }, 201);
  expect(related.idea_id).not.toBe(proposal.idea_id);
  const earlier = await post("/decisions", {
    proposal_id: related.proposal_id, expected_version: 1, action_key: crypto.randomUUID(),
    reason: "В другом формате сбились исключения.", return_condition: "После двух одинаковых экспортов.",
  }, 201);
  const history: TelegramMessage[] = (await run(callback(menu, "Найти прошлую причину"))).messages;
  expect(history[0].text).toContain(project.name);
  const emptyHistory = await reply(history[1], "Похожее название");
  expect(emptyHistory.messages[0].text).toContain("Решений по запросу нет");
  const [found]: TelegramMessage[] = (await run(callback(history[0], "Найти по этому проекту"))).messages;
  expect(found.text).toContain(earlier.reason);
  expect(found.text).toContain(earlier.return_condition);
  const historyCode = found.text.match(/RD-[0-9A-F]{12}/)?.[0];
  if (!historyCode) throw new Error("Missing code for the historical decision");
  expect((await reply(history[1], project.name.toUpperCase())).messages[0].text).toContain(historyCode);
  await page.getByRole("link", { name: "Решения", exact: true }).click();
  const lookup = page.getByLabel("Причина решения или код");
  await lookup.fill(historyCode);
  await lookup.press("Enter");
  await expect(page.getByRole("heading", { name: "Найдена 1 запись" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: earlierTitle })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByText(earlier.reason, { exact: true })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("id")).toBe(earlier.id);
  await page.getByRole("link", { name: "Открыть редакцию 1" }).click();
  await expect(page.getByRole("heading", { name: earlierTitle })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("id")).toBe(related.idea_id);
  expect(new URL(page.url()).searchParams.get("version")).toBe("1");

  if (!reused) await post(`/sources/${source_id}/revoke`);
  const unlinked = await page.request.delete("/owner/telegram/connection", {
    headers, data: { link_id: pairing.link_id, action: "unlink" },
  });
  expect(unlinked.status()).toBe(204);
});
