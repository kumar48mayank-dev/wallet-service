"use strict";

const ui = {
  start: document.querySelector("#start-demo"),
  status: document.querySelector("#session-status"),
  statusLabel: document.querySelector("#session-label"),
  notice: document.querySelector("#notice"),
  refresh: document.querySelector("#refresh-accounts"),
  create: document.querySelector("#new-account"),
  accounts: document.querySelector("#accounts-list"),
  empty: document.querySelector("#empty-accounts"),
  deposit: document.querySelector("#deposit-form"),
  depositFields: document.querySelector("#deposit-fields"),
  depositFeedback: document.querySelector("#deposit-feedback"),
  depositAccount: document.querySelector("#deposit-account"),
  transfer: document.querySelector("#transfer-form"),
  transferFields: document.querySelector("#transfer-fields"),
  transferFeedback: document.querySelector("#transfer-feedback"),
  from: document.querySelector("#transfer-from"),
  to: document.querySelector("#transfer-to"),
  activity: document.querySelector("#activity-list"),
  emptyActivity: document.querySelector("#empty-activity"),
};

const paise = new Intl.NumberFormat("en-IN");
const time = new Intl.DateTimeFormat(undefined, {hour: "numeric", minute: "2-digit"});
let accounts = [];
let active = false;
let busy = false;
let recentActivity = [];
const activityStorageKey = "wallet-demo-activity";

function element(tag, className, content) {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = content;
  return node;
}

function accountName(id) {
  return `Account ${String.fromCharCode(65 + accounts.findIndex(account => account.id === id))}`;
}

function options(select, choices, preferred = select.value) {
  select.replaceChildren(...choices.map(account => new Option(accountName(account.id), account.id)));
  if (choices.some(account => account.id === preferred)) select.value = preferred;
}

function renderAccounts() {
  ui.empty.hidden = accounts.length !== 0;
  ui.accounts.replaceChildren(...accounts.map(account => {
    const card = document.createElement("article");
    card.className = "account-card";
    const identity = document.createElement("div");
    const shortId = element("code", "account-id", account.id.slice(0, 8));
    shortId.title = account.id;
    identity.append(element("h3", "account-name", accountName(account.id)), shortId);
    const balance = element("p", "account-balance", paise.format(account.balance_paise));
    balance.append(element("span", "balance-unit", "paise"));
    card.append(identity, balance);
    return card;
  }));
  options(ui.depositAccount, accounts);
  options(ui.from, accounts);
  updateDestination();
}

function updateDestination() {
  options(ui.to, accounts.filter(account => account.id !== ui.from.value));
}

function renderControls() {
  ui.start.hidden = active;
  ui.start.disabled = busy;
  ui.status.classList.toggle("active", active);
  ui.statusLabel.textContent = active ? "Demo active" : "Demo ready";
  ui.refresh.disabled = !active || busy;
  ui.create.disabled = !active || busy || accounts.length >= 12;
  ui.depositFields.disabled = !active || busy || accounts.length === 0;
  ui.transferFields.disabled = !active || busy || accounts.length < 2;
}

function notice(message = "", failed = false, region = ui.notice) {
  if (region === ui.notice) region.hidden = !message;
  region.classList.toggle("error", failed);
  region.textContent = message;
}

function activityRow({title, description, icon, failed, recordedAt}) {
  const row = document.createElement("li");
  const mark = element("span", failed ? "activity-icon error" : "activity-icon", icon);
  mark.setAttribute("aria-hidden", "true");
  const detail = element("span", "activity-detail", "");
  detail.append(element("strong", "", title), element("span", "", description));
  const when = new Date(recordedAt);
  const stamp = element("time", "activity-time", time.format(when));
  stamp.dateTime = when.toISOString();
  row.append(mark, detail, stamp);
  return row;
}

function restoreActivity(sandbox) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(activityStorageKey));
    return sandbox && saved?.sandbox === sandbox && Array.isArray(saved.events) ? saved.events : [];
  } catch {
    return [];
  }
}

function renderActivity() {
  ui.activity.replaceChildren(...recentActivity.map(activityRow));
  ui.emptyActivity.hidden = recentActivity.length > 0;
}

function activity(title, description, icon, failed = false) {
  recentActivity = [{title, description, icon, failed, recordedAt: Date.now()}, ...recentActivity].slice(0, 8);
  try {
    sessionStorage.setItem(activityStorageKey, JSON.stringify({sandbox: accounts[0]?.id, events: recentActivity}));
  } catch {
    // The current page can still show activity when browser storage is unavailable.
  }
  renderActivity();
}

async function request(path, data, retry = true) {
  const options = {credentials: "same-origin"};
  if (data !== undefined) {
    options.method = "POST";
    options.headers = {
      "Content-Type": "application/json",
      "X-Wallet-Demo": "1",
      "Idempotency-Key": crypto.randomUUID(),
    };
    options.body = JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (error) {
    if (!retry || data === undefined) throw error;
    response = await fetch(path, options);
  }
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.message || "The request could not be completed.");
    error.status = response.status;
    throw error;
  }
  return payload;
}

function applySession(session) {
  const previousSandbox = accounts[0]?.id;
  active = session.active;
  accounts = session.accounts;
  if (accounts[0]?.id !== previousSandbox) {
    recentActivity = restoreActivity(accounts[0]?.id);
    renderActivity();
  }
  renderAccounts();
  renderControls();
}

function updateBalance(id, balance) {
  const account = accounts.find(item => item.id === id);
  if (account) account.balance_paise = balance;
}

async function perform(operation, failureTitle, feedback = ui.notice) {
  if (busy) return;
  busy = true;
  renderControls();
  notice("", false, feedback);
  try {
    await operation();
  } catch (error) {
    if (error.status === 410) {
      applySession({active: false, accounts: []});
    }
    const message = error.status ? error.message : "Could not reach the wallet service. Please try again.";
    notice(message, true, feedback);
    if (failureTitle && error.status !== 410) activity(failureTitle, message, "!", true);
  } finally {
    busy = false;
    renderControls();
  }
}

ui.start.addEventListener("click", () => perform(async () => {
  applySession(await request("/demo/session", {}, false));
  notice("", false, ui.transferFeedback);
  notice("", false, ui.depositFeedback);
  notice("Sandbox started. Try transferring paise from Account A to Account B.");
}));

ui.refresh.addEventListener("click", () => perform(async () => {
  const session = await request("/demo/session");
  applySession(session);
  notice(session.active ? "Balances refreshed." : "The sandbox expired. Start a new demo.", !session.active);
}));

ui.create.addEventListener("click", () => perform(async () => {
  const account = await request("/demo/accounts", {});
  accounts.push(account);
  renderAccounts();
  const name = accountName(account.id);
  activity("Account opened", `${name} · 0 paise`, "+");
  notice(`${name} is ready.`);
}, "Account refused"));

ui.from.addEventListener("change", updateDestination);

ui.deposit.addEventListener("submit", event => {
  event.preventDefault();
  const data = new FormData(ui.deposit);
  const account = data.get("account");
  const amount = Number(data.get("amount"));
  perform(async () => {
    const result = await request(`/demo/accounts/${account}/deposits`, {amount_paise: amount});
    updateBalance(account, result.balance_paise);
    renderAccounts();
    ui.deposit.elements.amount.value = "";
    const detail = `${paise.format(amount)} paise added to ${accountName(account)}.`;
    activity("Deposit completed", detail, "↓");
    notice(detail, false, ui.depositFeedback);
  }, "Deposit refused", ui.depositFeedback);
});

ui.transfer.addEventListener("submit", event => {
  event.preventDefault();
  const data = new FormData(ui.transfer);
  const source = data.get("source");
  const destination = data.get("destination");
  const amount = Number(data.get("amount"));
  perform(async () => {
    const result = await request("/demo/transfers", {
      from_account_id: source,
      to_account_id: destination,
      amount_paise: amount,
    });
    updateBalance(source, result.from_balance_paise);
    renderAccounts();
    ui.transfer.elements.amount.value = "";
    const detail = `${paise.format(amount)} paise · ${accountName(source)} → ${accountName(destination)}`;
    activity("Transfer completed", detail, "↔");
    const message = `${paise.format(amount)} paise transferred from ${accountName(source)} to ${accountName(destination)}.`;
    notice(message, false, ui.transferFeedback);
    try {
      const session = await request("/demo/session");
      applySession(session);
      if (!session.active) notice(`${message} The sandbox has expired.`, false, ui.transferFeedback);
    } catch {
      notice(`${message} Use Refresh to load the recipient’s new balance.`, false, ui.transferFeedback);
    }
  }, "Transfer refused", ui.transferFeedback);
});

perform(async () => applySession(await request("/demo/session")));
