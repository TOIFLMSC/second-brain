import { expect, test } from "@playwright/test";

test("selects projects across searches and restores an excluded project", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Пароль").fill("synthetic browser fixture phrase");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await page.getByRole("link", { name: "Проекты", exact: true }).click();
  const ids = ["Atlas", "Beacon", "Cedar"];
  let active = [ids[2]];
  await page.route("**/projects/codex", async route => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      expect(body.ids).toEqual(["Atlas", "Beacon"]);
      active = [...ids];
      return route.fulfill({ json: { included: 2 } });
    }
    return route.fulfill({json: {items: ids.map(name => ({
      id: name, name, state: active.includes(name) ? "active" : name === "Atlas" ? "excluded" : "new",
    }))}});
  });
  await page.getByRole("link", { name: "Добавить проект" }).click();
  await expect(page.getByRole("checkbox", { name: /Cedar/ })).toBeDisabled();
  const search = page.getByLabel("Поиск по названию");
  await search.fill("atlas");
  await page.keyboard.press("Tab");
  await page.getByRole("checkbox", { name: /Atlas/ }).focus();
  await page.keyboard.press("Space");
  await search.fill("beac");
  await page.getByRole("checkbox", { name: /Beacon/ }).check();
  await expect(page.getByText("Выбрано · 2")).toBeVisible();
  await page.getByRole("button", {name: "Добавить выбранные"}).click();
  await expect(page.getByRole("heading", {name: "Проекты", exact:true})).toBeVisible();
  await page.getByRole("link", {name:"Добавить проект"}).click();
  await page.getByRole("link", {name:"Создать вручную"}).click();
  await page.getByLabel("Название", {exact:true}).fill("Test portfolio");
  await page.getByLabel("Цель", {exact:true}).fill("Compare");
  await page.getByLabel("Вопрос", {exact:true}).fill("What changes?");
  await page.getByRole("button",{name:"Подтвердить вопрос"}).click();
  await expect(page.getByText("Паспорт подтверждён")).toBeVisible();
  await page.getByRole("link",{name:"К проектам"}).click();
  await page.getByRole("button",{name:"Убрать Test portfolio"}).click();
  await expect(page.getByRole("button",{name:"Убрать Test portfolio"})).toHaveCount(0);
  await page.reload();
  await page.getByRole("button",{name:/Убраны/}).click();
  await page.getByRole("button",{name:"Вернуть Test portfolio"}).click();
  await expect(page.getByRole("button",{name:"Вернуть Test portfolio"})).toHaveCount(0);
  await page.getByRole("button",{name:/В списке/}).click();
  await expect(page.getByRole("button",{name:"Изменить Test portfolio"}).or(page.getByRole("link",{name:"Изменить Test portfolio"}))).toBeVisible();
});