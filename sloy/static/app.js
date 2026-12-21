"use strict";

const $ = selector => document.querySelector(selector);
const titles = {A: "Орбита", B: "Рельеф", C: "Модуль"};
const states = {
  new: "Новый", paid: "Оплачен", refunded: "Возвращён", delivered: "Выдан",
  processing: "В обработке", succeeded: "Зачислено", failed: "Отклонено",
};
const commands = {
  start: "Создание платежа", succeed: "Подтверждение", fail: "Отказ",
  pay: "Оплата", cancel: "Отмена", deliver: "Выдача",
};
const accepted = {
  pay: "Оплата принята.", cancel: "Отмена принята. Деньги возвращены.",
  deliver: "Издание выдано.", succeed: "Подтверждение принято.", fail: "Отказ принят.",
};
const problems = {
  insufficient: "Недостаточно средств на момент запроса.",
  unpaid: "Запрос поступил до оплаты. Повтор возможен только в статусе «Оплачен».",
  refunded: "Заказ закрыт после возврата.", delivered: "Заказ уже выдан.",
  limit: "Достигнут лимит числа пополнений.", conflict: "Операция уже завершилась с другим исходом.",
  missing: "Запись не найдена.", invalid: "Проверьте данные запроса.",
  busy: "Сервер занят. Повторите запрос.",
  unknown: "Ответ не получен. Обновите данные и проверьте статус.",
};

function element(tag, text = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = text;
  item.className = className;
  return item;
}

function money(cents) {
  return "$" + (Math.abs(cents) / 100).toFixed(cents % 100 ? 2 : 0);
}

function paymentName(id) {
  return "Платёж …" + id.slice(-8);
}

function drawWallet() {
  const drawing = $(".engraving");
  for (let i = 0; i < 74; i++) {
    const ring = document.createElementNS(drawing.namespaceURI, "ellipse");
    ring.setAttribute("rx", 134);
    ring.setAttribute("ry", 67);
    const x = 100 + i * 4.9;
    const y = 174 - 58 * Math.sin(i / 12 - 2);
    ring.setAttribute("transform", `translate(${x} ${y}) rotate(${i * 2.8 - 43})`);
    drawing.append(ring);
  }
}

function updateActions(item, parent, choices) {
  const status = parent.querySelector(".status");
  if (status.dataset.state === item.status) return;
  status.dataset.state = item.status;
  status.textContent = states[item.status];
  const actions = parent.querySelector(".actions");
  const focused = actions.contains(document.activeElement);
  actions.replaceChildren();
  for (const [action, label, style] of choices) {
    const button = element("button", label, style);
    button.dataset.action = action;
    button.addEventListener("click", () => {
      if (button.ariaDisabled === "true") return;
      // A second tap on Pay can land here after the buttons change.
      if (action === "cancel" && item.status === "paid" &&
          !window.confirm(`Отменить заказ ${item.id}? Деньги вернутся в кошелёк, заказ закроется.`)) return;
      if (action === "deliver" &&
          !window.confirm(`Получить «${titles[item.id]}»? После выдачи вернуть деньги нельзя.`)) return;
      const batch = action === "race" ? ["pay", "cancel"] : [action];
      runCommands(button, parent, item.id, batch);
    });
    actions.append(button);
  }
  if (focused) {
    status.tabIndex = -1;
    status.focus({preventScroll: true});
  }
}

function renderOrder(order) {
  const book = $("#order-" + order.id);
  if (!book.querySelector(".book-info")) {
    book.append($("#description").content.cloneNode(true));
    book.querySelector("h3").textContent = titles[order.id];
    book.querySelector(".number").textContent = "Заказ " + order.id;
  }
  book.querySelector(".price").textContent = money(order.price);
  book.querySelector(".warning").hidden = order.status !== "paid";
  const options = {
    new: [["pay", "Оплатить", "primary"], ["race", "Оплатить и отменить одновременно", "subtle"]],
    paid: [
      ["deliver", "Получить издание", "primary"],
      ["cancel", "Отменить заказ", "outline"],
      ["pay", "Повторить оплату", "subtle"],
    ],
    refunded: [["cancel", "Повторить отмену", "outline"]],
    delivered: [],
  };
  updateActions(order, book, options[order.status]);
}

function renderPayment(payment) {
  let item = document.getElementById(payment.id);
  if (!item) {
    item = element("li");
    item.id = payment.id;
    item.dataset.id = payment.id;
    const info = element("div");
    info.title = payment.id;
    info.append(element("strong", money(payment.amount)), element("p", paymentName(payment.id), "muted"));
    const note = element("div", "", "note");
    note.setAttribute("role", "status");
    item.append(info, element("span", "", "status"), element("div", "", "actions"), note);
    $("#payments").prepend(item);
  }
  const options = {
    processing: [["succeed", "Подтвердить", "primary"], ["fail", "Отклонить", "outline"]],
    failed: [["fail", "Повторить отказ", "subtle"]],
    succeeded: [["succeed", "Повторить подтверждение", "subtle"]],
  };
  updateActions(payment, item, options[payment.status]);
}

function movement(entry) {
  const row = element("li");
  row.dataset.ref = entry.ref;
  row.dataset.kind = entry.kind;
  const label = {credit: "Пополнение", debit: "Покупка", refund: "Возврат"};
  const reference = entry.kind === "credit" ? paymentName(entry.ref) : `Заказ ${entry.ref} · ${titles[entry.ref]}`;
  const info = element("div");
  info.append(element("strong", label[entry.kind]), element("p", reference, "muted"));
  info.title = entry.ref;
  const date = new Date(entry.at).toLocaleString("ru-RU");
  const at = element("time", date, "muted");
  at.dateTime = entry.at;
  const positive = entry.amount > 0;
  const sum = (positive ? "+" : "−") + money(entry.amount);
  row.append(info, at, element("strong", sum, positive ? "income" : ""));
  return row;
}

// Only a complete GET snapshot publishes wallet state. POST responses describe
// individual commands and can arrive in a different order from their commits.
let revision = -1;
let validator;
function render(state) {
  if (state.revision < revision) return;
  if (state.revision === revision) {
    // An unchanged wallet may have a new validator after a restart.
    if (state.validator) validator = state.validator;
    return;
  }
  const balance = money(state.balance);
  if ($("#balance").textContent !== balance) $("#balance").textContent = balance;
  $("#balance").classList.toggle("long", balance.length > 7);
  state.orders.forEach(renderOrder);
  $("#race").disabled = false;
  $("#race").hidden = state.orders.some(order => order.id !== "C" && order.status !== "new");
  $("#attempts").hidden = !state.payments.length;
  state.payments.slice().reverse().forEach(renderPayment);
  $("#empty").textContent = "Здесь появятся зачисления, покупки и возвраты.";
  $("#empty").hidden = state.entries.length > 0;
  const history = document.createDocumentFragment();
  // History is append-only and delivered newest first.
  const previous = Number($("#entries").dataset.latest || 0);
  for (const entry of state.entries) {
    if (entry.id <= previous) break;
    history.append(movement(entry));
  }
  $("#entries").prepend(history);
  $("#entries").dataset.latest = state.entries[0]?.id || 0;
  validator = state.validator;
  revision = state.revision;
  $("#sync").dataset.revision = revision;
}

async function request(path, data) {
  const options = {cache: "no-store", signal: AbortSignal.timeout(10000)};
  if (data) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(data);
  }
  if (path === "state" && validator) options.headers = {"If-None-Match": validator};
  const response = await fetch("/api/" + path, options);
  if (response.status === 304 && path === "state") return {revision};
  const body = await response.json();
  if (path === "state") body.validator = response.headers.get("ETag");
  if (!response.ok && !body.error) throw new Error("Unexpected response");
  return body;
}

let requested = 0;
let reported = 0;
async function refresh() {
  const sequence = ++requested;
  let online = false;
  try {
    const snapshot = await request("state");
    if (!Number.isInteger(snapshot.revision)) throw new Error("Missing revision");
    render(snapshot);
    online = snapshot.revision >= revision;
  } catch {
    // Keep the last known, internally consistent snapshot visible.
  }
  if (sequence < reported) return;
  reported = sequence;
  const label = online ? "Данные актуальны" : "Нет связи";
  if ($("#sync").textContent !== label) $("#sync").textContent = label;
  $("#sync").classList.toggle("error", !online);
  $("#offline").hidden = online;
}

async function post(path, data, action, id) {
  let result;
  try {
    result = await request(path, data);
    if (!result.error && !states[result.status]) throw new Error("Missing status");
  } catch {
    result = {error: "unknown"};
  }
  const code = result.error || result.status;
  const message = result.error ? problems[code] || problems.unknown : accepted[action] || states[code];
  const ref = result.id || id;
  const title = titles[ref] ? "Заказ " + ref : ref ? paymentName(ref) : money(data.amount);
  const row = element("li");
  Object.assign(row.dataset, {id: ref || "", action, outcome: code});
  row.append(element("span", title + " · " + commands[action]),
             element("strong", message, result.error ? "error" : ""));
  $("#feedback").hidden = false;
  $("#results").prepend(row);
  return {...result, message};
}

async function runCommands(button, parent, id, batch) {
  button.ariaDisabled = "true";
  const note = parent.querySelector(".note");
  note.textContent = "Отправляем запрос…";
  const type = titles[id] ? "orders" : "payments";
  const messages = [];
  // An older batch may finish after a second command on the same card.
  // Keep its receipts in the log, but do not overwrite the latest feedback.
  const ticket = String(Number(note.dataset.ticket || 0) + 1);
  note.dataset.ticket = ticket;
  await Promise.all(batch.map(async (action, index) => {
    const result = await post(`${type}/${id}/${action}`, {}, action, id);
    const message = result.error ? commands[action] + " — " + result.message : result.message;
    messages[index] = element("p", message, result.error ? "error" : "");
    if (note.dataset.ticket === ticket) {
      note.replaceChildren(element("small", "Ответ на запрос", "muted"), ...messages.filter(Boolean));
    }
    await refresh();
  }));
  button.removeAttribute("aria-disabled");
}

$("#race").addEventListener("click", async event => {
  const button = event.currentTarget;
  if (button.ariaDisabled === "true") return;
  button.ariaDisabled = "true";
  await Promise.all(["A", "B"].map(id => {
    const card = $("#order-" + id);
    return runCommands(card.querySelector('[data-action="pay"]'), card, id, ["pay"]);
  }));
  button.removeAttribute("aria-disabled");
});

// Persist each unresolved request separately. Closing a tab or starting
// another payment must not change the identity or amount of the first one.
const prefix = "sloy.create.";
const input = $("#amount");
const submit = $("#start");
const startNote = $("#start-note");

function recover() {
  const box = $("#unresolved");
  box.replaceChildren();
  try {
    for (const name of Object.keys(localStorage).filter(key => key.startsWith(prefix))) {
      const key = name.slice(prefix.length);
      const amount = Number(localStorage.getItem(name));
      if (!Number.isSafeInteger(amount) || amount < 1 || amount > 1000000) continue;
      const row = element("div", `Нет ответа о создании платежа на ${money(amount)}. `, "alert");
      const retry = element("button", "Повторить запрос", "outline");
      if (!box.childElementCount) retry.id = "retry";
      retry.addEventListener("click", () => createPayment({amount, key}));
      row.append(retry);
      box.append(row);
    }
    submit.textContent = box.childElementCount ? "Создать новый" : "Пополнить";
    submit.disabled = false;
  } catch {
    storageWarning();
  }
}

function storageWarning() {
  startNote.textContent = "Для безопасного повтора платежа разрешите локальное хранение данных и обновите страницу.";
  submit.disabled = true;
}

let creating = false;
async function createPayment(data) {
  if (creating) return;
  try {
    localStorage.setItem(prefix + data.key, data.amount);
  } catch {
    storageWarning();
    return;
  }
  creating = true;
  submit.disabled = true;
  startNote.textContent = "Создаём платёж…";
  const result = await post("payments", data, "start");
  startNote.textContent = result.error ? result.message : paymentName(result.id) + " сохранён.";
  try {
    if (!result.error || ["invalid", "conflict", "limit"].includes(result.error)) localStorage.removeItem(prefix + data.key);
  } catch {
    storageWarning();
  }
  creating = false;
  recover();
  await refresh();
  $("#payments").scrollTop = 0;
}

function clearError() {
  $("#amount-error").hidden = true;
  input.removeAttribute("aria-invalid");
}
input.addEventListener("input", clearError);
document.querySelectorAll("[data-amount]").forEach(button => {
  button.addEventListener("click", () => {
    input.value = button.dataset.amount;
    clearError();
  });
});

$("#topup").addEventListener("submit", event => {
  event.preventDefault();
  const parts = /^(\d{1,5})(?:[.,](\d{1,2}))?$/.exec(input.value.trim());
  const amount = parts && Number(parts[1]) * 100 + Number((parts[2] || "").padEnd(2, "0"));
  if (!amount || amount > 1000000) {
    $("#amount-error").textContent = "Введите от $0.01 до $10000, не более двух цифр после запятой.";
    $("#amount-error").hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
    return;
  }
  createPayment({amount, key: crypto.randomUUID()});
});

$("#refresh").addEventListener("click", refresh);
window.addEventListener("storage", () => { if (!creating) recover(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
drawWallet();
recover();
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 3000);
