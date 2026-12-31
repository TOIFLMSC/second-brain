"use strict";

const root = document.querySelector("main");
const titles = {inbox: "Входящие", projects: "Проекты", decisions: "Решения", devices: "Устройства"};
let session = null;
let section = "inbox";
let requests = new AbortController();
let sleeping = null;
let hiddenFormAt = null;
let deadline = 0;
let lastAction = 0;
let logoutPending = false;
let unmount;
let workspaceStyle;
let suspendedClient;
let validUntil = Infinity;
let confirmation;
const loginStyle = document.querySelector('link[href="/portal.css"]');
const header = document.querySelector("header");

function element(tag, text) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  return node;
}

function button(text, action, primary = false) {
  const node = element("button", text);
  node.type = "button";
  if (!primary) node.className = "link";
  node.onclick = action;
  return node;
}

function screen(title) {
  const heading = element("h1", title);
  root.replaceChildren(heading);
  window.scrollTo(0, 0);
  return heading;
}

function message(text, role = "alert") {
  const node = element("p", text);
  node.setAttribute("role", role);
  return node;
}

function clear(preserveConfirmation = false) {
  if (!preserveConfirmation) confirmation?.close();
  requests.abort();
  requests = new AbortController();
  if (unmount) {
    unmount();
    unmount = null;
  }
  document.querySelector("#workspace")?.remove();
  workspaceStyle?.remove();
  loginStyle.disabled = false;
  header.hidden = false;
  validUntil = Infinity;
  document.title = "Second Brain";
  root.hidden = false;
  hiddenFormAt = null;
  root.replaceChildren();
}

async function call(path, body = {}, auth = session, keepalive = false) {
  const headers = {};
  const options = {cache: "no-store", redirect: "error", keepalive, headers};
  if (!keepalive) options.signal = requests.signal;
  if (path !== "access/state") {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = auth.csrf;
    if (auth.window) headers["X-Window"] = auth.window;
    if (auth.flow) headers["X-Flow"] = auth.flow;
    options.body = JSON.stringify(body);
  }
  const pending = fetch("/" + path, options);
  body = null;
  delete options.body;
  const response = await pending;
  if (!response.ok) {
    throw Object.assign(new Error("Access"), {
      status: response.status, retry: Number(response.headers.get("Retry-After"))
    });
  }
  return response.json();
}

function lock() {
  if (session && !logoutPending) call("access/lock", {}, session, true).catch(() => {});
  session = null;
  sleeping = null;
  clear();
}

function unavailable() {
  lock();
  screen("Нет связи с ПК");
  root.append(message("Данные скрыты. Проверьте соединение."),
    button("Повторить", begin, true));
}

function field(form, name, label, type, autocomplete, length, numeric = false) {
  const row = element("label", label);
  const input = element("input");
  Object.assign(input, {name, type, autocomplete, required: true, maxLength: length,
    spellcheck: false, autocapitalize: "none"});
  if (numeric) {
    input.inputMode = "numeric";
    input.pattern = "[0-9]{6}";
  }
  row.append(input);
  form.append(row);
  return input;
}

function login(state) {
  const labels = {
    password: ["Вход", "Войти"],
    code: ["Подтверждение входа", "Продолжить"],
    pin: ["Разблокировка", "Разблокировать"]
  };
  const [title, action] = labels[state.step];
  screen(title);
  const error = message("");
  const form = element("form");
  root.append(form);
  let backup = false;
  if (state.step === "password") {
    field(form, "login", "Логин", "text", "username", 96);
    field(form, "password", "Пароль", "password", "current-password", 512);
  }
  if (state.step === "code") {
    const factor = element("div");
    const toggle = button("", () => {
      backup = !backup;
      error.textContent = "";
      changeFactor().focus();
    });
    function changeFactor() {
      factor.replaceChildren();
      toggle.textContent = backup ? "Использовать Google Authenticator" : "Использовать резервный код";
      const input = backup
        ? field(factor, "code", "Резервный код", "text", "off", 24)
        : field(factor, "code", "Код Google Authenticator", "text", "one-time-code", 6, true);
      if (backup) input.pattern = "[0-9a-f]{24}";
      return input;
    }
    changeFactor();
    form.append(factor, toggle);
  }
  const pin = state.step === "pin"
    ? field(form, "pin", "PIN · 6 цифр", "password", "off", 7, true)
    : null;
  const submit = element("button", action);
  submit.type = "submit";
  form.append(error, submit);
  if (pin) {
    // Keep one extra character so a long paste cannot submit its first six digits.
    const submitPin = () => {
      if (!submit.disabled && /^[0-9]{6}$/.test(pin.value)) form.requestSubmit();
    };
    pin.addEventListener("input", submitPin);
    pin.addEventListener("change", submitPin);
  }
  if (!root.hidden) form.querySelector("input").focus({preventScroll: true});
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    if (pin && (!form.isConnected || root.hidden || document.hidden || !/^[0-9]{6}$/.test(pin.value))) return;
    submit.disabled = true;
    if (pin) pin.readOnly = true;
    error.textContent = "";
    const signal = requests.signal;
    try {
      const pending = call("access/step", Object.fromEntries(new FormData(form)), state);
      form.reset();
      const result = await pending;
      if (signal.aborted) return;
      if (result.step) return login({...state, ...result});
      if (document.hidden || root.hidden) {
        call("access/lock", {}, result, true).catch(() => {});
        return;
      }
      session = result;
      lastAction = Date.now();
      deadline = lastAction + 300000;
      if (session.workspace === "full" && new URLSearchParams(location.search).get("access") === "devices") {
        history.replaceState(null, "", "/");
        return load("devices");
      }
      openWorkspace();
    } catch (err) {
      if (signal.aborted) return;
      if (err.status === 429) {
        error.textContent = "Слишком много попыток. Повторите через " + err.retry + " с.";
      } else if (err.status === 401 || err.status === 400) {
        error.textContent = state.step === "password" ? "Проверьте логин и пароль."
          : state.step === "pin" ? "Проверьте PIN и повторите."
          : backup ? "Проверьте резервный код." : "Введите свежий код из приложения.";
      } else if (err.status === 409 || err.status === 403) {
        screen("Время входа истекло");
        root.append(button("Начать заново", begin));
        return;
      } else if (root.hidden || document.hidden) {
        screen("Нет связи с ПК");
        root.append(button("Повторить", begin, true));
        return;
      } else return unavailable();
      if (pin) pin.readOnly = false;
      submit.disabled = false;
      if (!root.hidden) form.querySelector("input").focus();
    }
  };
}

async function begin() {
  lock();
  if (document.hidden) return;
  screen("Проверяем доступ…");
  const signal = requests.signal;
  try {
    const fetchState = () => call("access/state");
    const state = navigator.locks?.request
      ? await navigator.locks.request("second-brain:access-state", {signal}, fetchState)
      : await fetchState();
    if (signal.aborted) return;
    login(state);
  } catch {
    if (!signal.aborted) unavailable();
  }
}

function navigation() {
  const nav = element("nav");
  if (session.workspace) {
    nav.append(button("К рабочему столу", openWorkspace));
    root.append(nav);
    return;
  }
  for (const name of ["inbox", "projects", "decisions"]) {
    const item = button(titles[name], () => load(name));
    if (section === name) item.setAttribute("aria-current", "page");
    nav.append(item);
  }
  root.append(nav);
}

function actions() {
  root.append(button("Обновить", () => load(section)), button("Заблокировать", begin, true));
  if (section !== "devices") root.append(button("Устройства", () => load("devices")));
  root.append(button("Выйти", logout));
}

function records(rows) {
  if (!rows.length) root.append(message("Пока нет доступных записей.", "status"));
  for (const row of rows) {
    const item = element("section");
    item.append(element("b", row.title), element("p", row.summary));
    if (row.detail) item.append(element("p", row.detail));
    if (row.date) item.append(element("small", new Date(row.date).toLocaleString("ru")));
    root.append(item);
  }
}

function devices(rows) {
  for (const row of rows) {
    const item = element("section");
    const used = new Date(row.used * 1000).toLocaleString("ru");
    item.append(element("b", row.current ? "Этот браузер" : row.name), element("p", used));
    if (!row.current) item.append(button("Завершить сеанс", () => confirmRevoke(row.id)));
    root.append(item);
  }
  if (rows.length > 1) {
    root.append(button("Завершить все остальные", () => confirmRevoke("others")));
  } else root.append(message("Других активных сеансов нет.", "status"));
}

function confirmRevoke(target) {
  screen(titles.devices);
  navigation();
  const item = element("section");
  item.append(element("b", target === "others"
    ? "Завершить все остальные сеансы?" : "Завершить сеанс другого браузера?"),
    element("p", "На этом устройстве доступ сохранится."),
    button("Завершить", () => load("devices", target), true),
    button("Отмена", () => load("devices")));
  root.append(item);
  actions();
}

function confirmAction(path) {
  if (confirmation) return Promise.resolve(null);
  const dialog = element("dialog");
  confirmation = dialog;
  dialog.className = "portal-confirm";
  const form = element("form");
  const action = path.endsWith("/decision") ? "Сохранить решение"
    : path.endsWith("/analysis") ? "Запустить анализ пачки"
    : path.endsWith("/operations") ? "Изменить состав пачек"
    : path.endsWith("/sync") ? "Обновить пачки"
    : path.endsWith("/vote") ? "Сохранить оценку"
    : path.startsWith("/brief/comparisons/") ? "Обновить сравнение"
    : path.startsWith("/owner/telegram/qr-login") ? "Подтвердить действие с аккаунтом Telegram"
    : path.startsWith("/owner/telegram/connection") ? "Изменить подключение Telegram"
    : path.startsWith("/brief/grouping") ? "Изменить группировку"
    : path === "/brief/links" ? "Связать публикации"
    : path === "/handoffs" ? "Подготовить черновик"
    : path.endsWith("/retry") ? "Повторить обработку"
    : path.endsWith("/revoke") ? "Отозвать доступ к источнику"
    : path.startsWith("/telegram-topic-watch/") ? "Сохранить проверку темы"
    : path.startsWith("/sources") || path.startsWith("/rss/sources") ? "Подтвердить действие с источником"
    : path === "/brief/feedback/undo" ? "Отменить отзыв"
    : path === "/brief/feedback" ? "Сохранить отзыв"
    : path === "/research/settings" ? "Сохранить настройки исследований"
    : path === "/brief/schedule/actions" ? "Изменить расписание обзора"
    : path.endsWith("/pause") ? "Изменить состояние источника"
    : path === "/decisions" ? "Сохранить решение" : path === "/inbox/captures"
    ? "Добавить находку" : path.endsWith("/archive") ? "Убрать проект"
    : path.endsWith("/restore") ? "Вернуть проект" : path.endsWith("/confirm")
    ? "Подтвердить паспорт проекта" : "Сохранить проект";
  form.append(element("h2", action));
  const input = field(form, "code", "Код Google Authenticator", "text", "one-time-code", 6, true);
  const submit = element("button", "Подтвердить");
  submit.className = "button primary";
  const cancelButton = button("Отмена", () => dialog.close());
  cancelButton.className = "button secondary";
  form.append(submit, cancelButton);
  dialog.append(form);
  document.body.append(dialog);
  return new Promise(resolve => {
    dialog.onclose = () => {
      if (confirmation === dialog) confirmation = null;
      form.reset();
      dialog.remove();
      resolve(null);
    };
    form.onsubmit = event => {
      event.preventDefault();
      resolve(input.value);
      form.reset();
      dialog.close();
    };
    dialog.showModal();
    input.focus();
  });
}

async function workspaceRequest(path, method, body, signal) {
  const lifetime = requests.signal;
  if (!session || sleeping || lifetime.aborted || document.hidden) throw new Error("Access");
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  signal?.addEventListener("abort", cancel);
  lifetime.addEventListener("abort", cancel);
  try {
    let code;
    if (method !== "GET" && path !== "/brief/feedback/preview") {
      const allowed = /^(?:\/decisions|\/inbox\/captures|\/research\/settings|\/brief\/schedule\/actions|\/(?:rss\/)?sources\/[a-f0-9-]{36}\/pause|\/projects(?:\/[a-f0-9-]{36}(?:\/(?:archive|restore|confirm))?)?)$/;
      if (!session.actions || (!allowed.test(path) && !["/brief/feedback", "/brief/feedback/undo"].includes(path))) {
        return new Response(null, {status: 403});
      }
      const auth = session;
      code = await confirmAction(path);
      if (!code && lifetime.aborted && session === auth && !sleeping) openWorkspace();
      if (!code || session !== auth || sleeping || document.hidden) return new Response(null, {status: 409});
      if (lifetime.aborted) {
        // Only the pending command survives switching to the authenticator.
        // Refresh the entire workspace after the server confirms or rejects it.
        const response = await workspaceRequestAfterResume(auth, path, method, body, code);
        return response;
      }
    }
    const response = await fetch("/workspace", {
      method: "POST", cache: "no-store", redirect: "error", signal: controller.signal,
      headers: {"Content-Type": "application/json", "X-CSRF-Token": session.csrf,
        "X-Window": session.window},
      body: JSON.stringify({path, method, body, code})
    });
    if (lifetime.aborted || Date.now() >= deadline) throw new Error("Access");
    if (response.status === 401) {
      begin();
      throw new Error("Access");
    }
    const expiry = response.headers.get("X-Second-Brain-Access-Until");
    if (expiry) validUntil = Math.min(validUntil, Date.parse(expiry));
    return response;
  } finally {
    lifetime.removeEventListener("abort", cancel);
    signal?.removeEventListener("abort", cancel);
  }
}

async function workspaceRequestAfterResume(auth, path, method, body, code) {
  const signal = requests.signal;
  try {
    const result = await call("workspace", {path, method, body, code}, auth);
    if (signal.aborted) return new Response(null, {status: 409});
    if (path === "/decisions") history.replaceState(null, "", "/?view=entry&id=" + result.id);
    if (path === "/inbox/captures") history.replaceState(null, "", "/?view=capture-detail&id=" + result.capture_id);
    if (path === "/projects") history.replaceState(null, "", "/?view=projects&id=" + result.id);
    openWorkspace();
  } catch (error) {
    if (!signal.aborted) {
      if (error.status === 401) begin();
      else {
        screen("Действие не подтверждено");
        root.append(message("Проверьте результат в рабочем столе."), button("К рабочему столу", openWorkspace));
      }
    }
  }
  return new Response(null, {status: 409});
}

async function openOriginal(signal) {
  if (document.body.dataset.original) {
    location.reload();
    return;
  }
  const current = session;
  const original = window.fetch.bind(window);
  const send = async (operation, requestSignal) => {
    if (signal.aborted || session !== current || document.hidden) throw new Error("Access");
    const response = await original("/workspace", {
      method: "POST", cache: "no-store", redirect: "error", signal: requestSignal,
      headers: {"Content-Type":"application/json", "X-Window":current.window, "X-CSRF-Token":current.csrf},
      body: JSON.stringify(operation)
    });
    if (response.status === 401 || signal.aborted) {
      if (!signal.aborted) begin();
      throw new Error("Access");
    }
    const expiry = response.headers.get("X-Second-Brain-Access-Until");
    if (expiry) validUntil = Math.min(validUntil, Date.parse(expiry));
    return response;
  };
  const {assets} = await (await send({method:"GET", path:"/session"})).json();
  if (signal.aborted || document.hidden) return;
  if (navigator.serviceWorker) {
    await navigator.serviceWorker.register("/media-worker.js");
    await navigator.serviceWorker.ready;
    navigator.serviceWorker.addEventListener("message", async event => {
      if (event.source !== navigator.serviceWorker.controller || !event.ports.length) return;
      const port = event.ports[0];
      try {
        const {path, byte_range} = event.data;
        const result = await send({method:"GET", path, byte_range}, signal);
        const body = await result.arrayBuffer();
        if (signal.aborted) throw new Error("Access");
        port.postMessage({body, status:result.status, headers:[...result.headers]}, [body]);
      } catch {
        port.postMessage(null);
      } finally {
        port.close();
      }
    }, {signal});
  }
  if (signal.aborted || document.hidden) return;
  window.fetch = async (input, options = {}) => {
    const url = new URL(input, location.href);
    if (url.origin !== location.origin) throw new Error("Access");
    if (url.pathname.startsWith("/access/")) return original(input, options);
    if (url.pathname === "/workspace" && options.headers?.["X-Window"] === current.window) {
      return original(input, options);
    }
    const method = options.method || "GET";
    const path = url.pathname + url.search;
    const body = options.body ? JSON.parse(options.body) : undefined;
    const read = method === "GET" || path.startsWith("/sources/catalog/private-history/") ||
      (path.startsWith("/telegram-batches/") && (path.endsWith("/preview") || path.endsWith("/handoff"))) ||
      ["/brief/feedback/preview", "/brief/grouping/preview", "/handoffs", "/sources/check",
       "/rss/sources/check", "/sources/catalog", "/sources/catalog/topics"].includes(path);
    const confirm = !read;
    const code = confirm ? await confirmAction(path) : undefined;
    if (confirm && !code) return new Response(null, {status:path.endsWith("/analysis") ? 403 : 409});
    return send({method, path, body, code}, options.signal);
  };
  const container = element("div");
  document.body.dataset.original = "loaded";
  container.id = "root";
  document.body.append(container);
  workspaceStyle = element("link");
  workspaceStyle.rel = "stylesheet";
  workspaceStyle.href = assets[1];
  document.head.append(workspaceStyle);
  loginStyle.disabled = true;
  header.hidden = root.hidden = true;
  unmount = () => {
    suspendedClient = null;
    container.remove();
    // The original React entry has no unmount export. Discard the entire document.
    location.reload();
  };
  await import(assets[0]);
}

async function openWorkspace() {
  if (!session?.workspace) return load("inbox");
  clear();
  section = "workspace";
  screen("Проверяем доступ…");
  const signal = requests.signal;
  try {
    if (session.workspace === "full") return await openOriginal(signal);
    const app = await import("/workspace.js");
    if (signal.aborted) return;
    workspaceStyle = element("link");
    workspaceStyle.rel = "stylesheet";
    workspaceStyle.href = "/workspace.css";
    const ready = new Promise((resolve, reject) => {
      workspaceStyle.onload = resolve;
      workspaceStyle.onerror = reject;
    });
    document.head.append(workspaceStyle);
    await ready;
    if (signal.aborted) return;
    await call("access/check");
    if (signal.aborted || document.hidden) return;
    loginStyle.disabled = true;
    header.hidden = true;
    root.replaceChildren();
    root.hidden = true;
    const container = element("div");
    container.id = "workspace";
    document.body.append(container);
    unmount = app.mount(container, workspaceRequest, {
      expire: begin, manage: () => { clear(); load("devices"); }
    });
  } catch {
    if (!signal.aborted) unavailable();
  }
}

async function load(name, target = "") {
  if (!session || sleeping || document.hidden) return;
  section = name;
  screen("Проверяем доступ…");
  const signal = requests.signal;
  const path = target ? "access/revoke" : name === "devices" ? "access/devices" : "read/" + name;
  try {
    const data = await call(path, target ? {target} : {});
    if (signal.aborted || name !== section || document.hidden) return;
    if (Date.now() >= deadline) return begin();
    screen(titles[name]);
    navigation();
    if (name === "devices") devices(data.devices);
    else records(data.records);
    actions();
  } catch (err) {
    if (signal.aborted) return;
    if (err.status === 401 || err.status === 403) return begin();
    screen("Нет связи с ПК");
    root.append(message("Данные скрыты. Проверьте соединение."),
      button("Повторить", () => load(name), true), button("Заблокировать", begin));
  }
}

async function logout() {
  logoutPending = true;
  clear();
  screen("Проверяем доступ…");
  try {
    const result = await call("access/logout", {}, session, true);
    if (result.loggedOut !== true) throw new Error("Logout not confirmed");
  } catch {
    screen("Выход не подтверждён");
    root.append(message("Проверьте соединение."), button("Повторить выход", logout, true));
    return;
  }
  logoutPending = false;
  session = null;
  begin();
}

function hide() {
  if (logoutPending || hiddenFormAt !== null) return;
  const form = session ? null : root.querySelector("form");
  if (form && !(form.elements.pin && form.querySelector("button[type=submit]").disabled)) {
    root.hidden = true;
    hiddenFormAt = Date.now();
    if (form.elements.password) form.elements.password.value = "";
    if (form.elements.pin) form.elements.pin.value = "";
    if (form.elements.code) form.elements.code.value = "";
    return;
  }
  if (sleeping && !sleeping.resuming) return;
  if (confirmation) {
    confirmation.querySelector("form").reset();
    confirmation.hidden = true;
  }
  if (session?.workspace === "full" && (confirmation || new URLSearchParams(location.search).get("view") === "telegram")) {
    suspendedClient = document.getElementById("root");
    suspendedClient?.remove();
    document.title = "Second Brain";
  } else {
    clear(Boolean(confirmation));
  }
  if (session) {
    sleeping = {
      since: Date.now(),
      ready: call("access/sleep", {}, session, true).then(() => true, () => false)
    };
  }
}

async function show() {
  if (document.hidden || logoutPending) return;
  if (hiddenFormAt !== null) {
    if (Date.now() - hiddenFormAt >= 300000) return begin();
    hiddenFormAt = null;
    root.hidden = false;
    root.querySelector("input")?.focus({preventScroll: true});
    return;
  }
  if (!sleeping) {
    if (!root.hasChildNodes()) begin();
    return;
  }
  const pause = sleeping;
  if (pause.resuming) return;
  pause.resuming = true;
  screen("Проверяем доступ…");
  const signal = requests.signal;
  try {
    const ready = await pause.ready;
    if (signal.aborted || sleeping !== pause || document.hidden) return;
    if (!ready || Date.now() - pause.since >= 300000) return begin();
    await call("access/resume");
    if (signal.aborted || sleeping !== pause || document.hidden) return;
    sleeping = null;
    deadline = Date.now() + 300000;
    if (suspendedClient) {
      document.body.append(suspendedClient);
      suspendedClient = null;
      root.hidden = header.hidden = true;
      if (!confirmation) return;
    }
    if (confirmation) {
      confirmation.hidden = false;
      confirmation.querySelector("input").focus();
    } else if (section === "workspace") openWorkspace();
    else load(section);
  } catch {
    if (!signal.aborted) begin();
  }
}

async function verify(active) {
  if (!session || sleeping || logoutPending || document.hidden) return;
  const now = Date.now();
  if (now >= deadline) return begin();
  if (active && now - lastAction < 12000) return;
  if (active) lastAction = now;
  const signal = requests.signal;
  try {
    await call(active ? "access/active" : "access/check");
    if (active && !signal.aborted) deadline = now + 300000;
  } catch (err) {
    if (signal.aborted) return;
    if (err.status === 401 || err.status === 403) begin();
    else unavailable();
  }
}

document.addEventListener("visibilitychange", () => document.hidden ? hide() : show());
window.addEventListener("pagehide", hide);
window.addEventListener("pageshow", event => { if (event.persisted) show(); });
document.addEventListener("freeze", hide);
document.addEventListener("resume", show);
for (const name of ["pointerdown", "keydown", "wheel", "touchmove"]) {
  document.addEventListener(name, event => {
    if (event.isTrusted) verify(true);
  }, {capture: true, passive: true});
}
setInterval(() => verify(false), 30000);
setInterval(() => {
  if (session && !logoutPending && Date.now() >= Math.min(deadline, validUntil)) begin();
}, 1000);
begin();
