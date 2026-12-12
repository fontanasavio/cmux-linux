"use strict";
// Tudo que vem do servidor entra na tela por textContent: o texto de um card pode ter HTML, e nunca é interpretado.
// Sem style="" nem script inline: a CSP bloqueia os dois. Cores e formas vêm de classes do style.css.
const COLUMNS = [["todo", "To do"], ["doing", "In progress"], ["done", "Done"]];
const TAG_COLOR = { feature: "teal", bug: "pink", idea: "purple", doubt: "gray", waiting: "amber" };
const PRIORITY_COLOR = { urgent: "red", high: "orange", medium: "yellow", low: "blue" };
const PRIORITY_LABEL = { urgent: "Urgente", high: "Alta", medium: "Média", low: "Baixa" };
const PLUS = "M12 5v14M5 12h14";
const app = document.getElementById("app");
const state = { workspaces: [], ws: localStorage.getItem("ws"), tab: localStorage.getItem("tab") || "todo", tasks: [], adding: false, sheet: null, open: new Set(), error: "" };

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null) el.append(kid);
  return el;
}

function icon(path, size = 22) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  for (const [k, v] of Object.entries({ viewBox: "0 0 24 24", width: size, height: size, fill: "none", stroke: "currentColor", "stroke-width": 2.25, "stroke-linecap": "round", "aria-hidden": "true" })) svg.setAttribute(k, v);
  const d = document.createElementNS(ns, "path");
  d.setAttribute("d", path);
  svg.append(d);
  return svg;
}

async function call(method, path, body) {
  const res = await fetch(path, { method, credentials: "same-origin", headers: { "X-Requested-With": "cmux-tasks", "Content-Type": "application/json" },
                                  body: body && JSON.stringify(body) });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== "/api/login") { showLogin(); throw new Error("login"); }
  if (!res.ok) throw new Error(data.error || `Erro ${res.status}`);
  return data;
}

function when(iso) {
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const options = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
  if (d.getFullYear() !== new Date().getFullYear()) options.year = "numeric";
  return d.toLocaleString("pt-BR", options);
}

function showLogin(message = "") {
  state.workspaces = [];  // sem isso o refresh de 15 s recria esta tela e apaga o que a pessoa digitou
  state.adding = false;
  document.body.classList.remove("locked");
  const err = h("div", { class: "err", role: "alert" }, message);
  const user = h("input", { name: "username", autocomplete: "username", autocapitalize: "none", autocorrect: "off", required: true, placeholder: "Usuário", "aria-label": "Usuário" });
  const pass = h("input", { name: "password", type: "password", autocomplete: "current-password", required: true, placeholder: "Senha", "aria-label": "Senha" });
  const submit = h("button", { class: "primary" }, "Entrar");
  const form = h("form", { class: "login", onsubmit: async (e) => {
    e.preventDefault();
    submit.disabled = true;
    try { await call("POST", "/api/login", { username: user.value, password: pass.value }); start(); }
    catch (x) { err.textContent = x.message; pass.value = ""; }
    finally { submit.disabled = false; }
  } }, h("h1", {}, "Tasks"), h("div", { class: "group" }, user, pass), err, submit);
  app.replaceChildren(form);
}

async function act(path, body) {
  try { await call("POST", path, { ws: state.ws, ...body }); state.error = ""; await refresh(); return true; }
  catch (e) { if (e.message !== "login") { state.error = e.message; render(); } return false; }
}

function chip(label, color) {
  return h("span", { class: `chip c-${color}` }, label);
}

function card(t) {
  const waiting = t.tags.includes("waiting");
  const chips = [...(t.priority ? [chip(PRIORITY_LABEL[t.priority] || t.priority, PRIORITY_COLOR[t.priority] || "gray")] : []),
                 ...t.tags.map((g) => chip(g, TAG_COLOR[g] || "gray")),
                 ...(t.result ? [chip(t.result === "ok" ? "OK" : "Failed", t.result === "ok" ? "teal" : "red")] : [])];
  const toggle = (el) => { el.classList.toggle("open"); const on = el.classList.contains("open"); el.setAttribute("aria-expanded", String(on)); on ? state.open.add(t.id) : state.open.delete(t.id); };
  const desc = t.description ? h("div", { class: "desc" + (state.open.has(t.id) ? " open" : ""), role: "button", tabindex: "0", "aria-expanded": String(state.open.has(t.id)),
                                          onclick: (e) => toggle(e.currentTarget), onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(e.currentTarget); } } }, t.description) : null;
  const stamps = [t.created_at && `Criado ${when(t.created_at)}`, t.resolved_at && `Resolvido ${when(t.resolved_at)}`].filter(Boolean);
  const move = h("select", { class: "act move", "aria-label": "Mover para", onchange: (e) => e.target.value && act(`/api/tasks/${t.id}/move`, { column: e.target.value }) },
                 h("option", { value: "" }, "Mover…"), ...COLUMNS.filter(([c]) => c !== t.column).map(([c, name]) => h("option", { value: c }, name)));
  return h("article", { class: "card" + (waiting ? " waiting" : "") },
           h("span", { class: `ring ${t.column}`, "aria-hidden": "true" }),
           h("div", { class: "body" },
             h("div", { class: "title" }, h("span", { class: "num" }, `#${t.number ?? "?"}`), t.title),
             chips.length ? h("div", { class: "chips" }, chips) : null, desc,
             stamps.length ? h("div", { class: "stamp" }, stamps.join(" · ")) : null,
             h("div", { class: "actions" }, move,
               ...(waiting ? [h("button", { class: "act ok", onclick: () => act(`/api/tasks/${t.id}/resolve`, { result: "ok" }) }, "OK"),
                              h("button", { class: "act fail", onclick: () => act(`/api/tasks/${t.id}/resolve`, { result: "failed" }) }, "Failed")] : []))));
}

function buildSheet() {
  const title = h("input", { required: true, maxlength: 200, placeholder: "Título", "aria-label": "Título", autocomplete: "off", enterkeyhint: "next" });
  const desc = h("textarea", { rows: 4, maxlength: 4000, placeholder: "Descrição", "aria-label": "Descrição" });
  const column = h("select", { "aria-label": "Coluna" }, ...COLUMNS.map(([c, name]) => h("option", { value: c, selected: c === state.tab }, name)));
  const priority = h("select", { "aria-label": "Prioridade" }, h("option", { value: "" }, "Nenhuma"), ...Object.keys(PRIORITY_COLOR).map((p) => h("option", { value: p }, PRIORITY_LABEL[p])));
  const boxes = Object.keys(TAG_COLOR).map((g) => h("input", { type: "checkbox", value: g }));
  const err = h("div", { class: "err", role: "alert" });
  const create = h("button", { class: "text-btn" }, "Criar");
  const form = h("form", { class: "sheet", role: "dialog", "aria-modal": "true", "aria-label": "Nova task", onsubmit: async (e) => {
    e.preventDefault();
    create.disabled = true;  // dois toques seguidos criariam a task duas vezes
    const ok = await act("/api/tasks", { title: title.value, description: desc.value || undefined, column: column.value, priority: priority.value || undefined,
                                         tags: boxes.filter((b) => b.checked).map((b) => b.value) });
    if (ok) closeSheet(); else { err.textContent = state.error; state.error = ""; create.disabled = false; }
  } },
    h("div", { class: "grabber" }),
    h("div", { class: "sheet-bar" }, h("button", { type: "button", class: "text-btn", onclick: closeSheet }, "Cancelar"), h("h2", {}, "Nova task"), create),
    h("div", { class: "group" }, title, desc),
    h("div", { class: "group" }, h("label", { class: "row" }, h("span", {}, "Coluna"), column), h("label", { class: "row" }, h("span", {}, "Prioridade"), priority)),
    h("div", { class: "tags" }, Object.keys(TAG_COLOR).map((g, i) => h("label", { class: `tag c-${TAG_COLOR[g]}` }, boxes[i], h("span", {}, g)))),
    err);
  return h("div", { class: "overlay", onclick: (e) => { if (e.target === e.currentTarget) closeSheet(); } }, form);
}

function openSheet() {
  state.sheet = buildSheet();  // o mesmo elemento sobrevive aos render(): o texto digitado não se perde
  state.adding = true;
  render();
  state.sheet.querySelector("input").focus();
}

function closeSheet() {
  state.adding = false;
  state.sheet = null;
  render();
  refresh();
}

function render() {
  const count = (c) => state.tasks.filter((t) => t.column === c).length;
  const board = COLUMNS.map(([c, name]) => {
    const items = state.tasks.filter((t) => t.column === c);
    return h("section", { class: "col" + (c === state.tab ? " on" : "") }, h("h2", {}, name, h("span", { class: "count" }, String(items.length))),
             items.length ? items.map(card) : h("p", { class: "empty" }, "Nenhuma task"));
  });
  app.replaceChildren(...[  // replaceChildren(null) escreve a palavra "null" na tela; por isso o filter(Boolean)
    h("header", { class: "nav" },
      h("button", { class: "text-btn", onclick: async () => { await call("POST", "/api/logout").catch(() => {}); showLogin(); } }, "Sair"),
      h("button", { class: "add", "aria-label": "Nova task", onclick: openSheet }, icon(PLUS))),
    h("div", { class: "title-block" },
      h("div", { class: "kicker" }, "Tasks"),
      h("div", { class: "picker" }, h("select", { "aria-label": "Workspace", onchange: (e) => { state.ws = e.target.value; localStorage.setItem("ws", state.ws); refresh(); } },
        state.workspaces.map((w) => h("option", { value: w, selected: w === state.ws }, w))))),
    state.error ? h("div", { class: "err", role: "alert" }, state.error) : null,
    h("div", { class: "seg-wrap" }, h("div", { class: "seg", role: "tablist" }, COLUMNS.map(([c, name]) =>
      h("button", { class: c === state.tab ? "on" : "", role: "tab", "aria-selected": String(c === state.tab), onclick: () => { state.tab = c; localStorage.setItem("tab", c); render(); } },
        name, h("span", { class: "count" }, String(count(c))))))),
    h("div", { class: "board" }, board),
    state.adding ? state.sheet : null,
  ].filter(Boolean));
  document.body.classList.toggle("locked", state.adding);
}

async function refresh() {
  if (state.adding) return;  // não atropela o formulário em edição
  try {
    const list = await call("GET", `/api/tasks?ws=${encodeURIComponent(state.ws)}`);
    state.tasks = list.map((t) => ({ ...t, tags: t.tags || [], title: t.title || "" }));  // a CLI omite `tags` quando o card não tem nenhuma
    state.error = "";
  }
  catch (e) { if (e.message === "login") return; state.error = e.message; }
  render();
}

async function start() {
  try {
    const me = await call("GET", "/api/me");
    state.workspaces = me.workspaces;
    if (!state.workspaces.includes(state.ws)) state.ws = state.workspaces[0];
    await refresh();
  } catch (e) { if (e.message !== "login") showLogin(e.message); }
}

setInterval(() => document.visibilityState === "visible" && state.workspaces.length && refresh(), 15000);
document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && state.workspaces.length && refresh());
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.adding) closeSheet(); });
start();
