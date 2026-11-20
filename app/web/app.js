"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const REFRESH_MS = 15000;
const TOAST_MS = 3500;

if (tg) {
  tg.ready();
  tg.expand();
  if (tg.isVersionAtLeast("6.9")) {  // the panel has its own dark theme, so Telegram's frame has to match it
    tg.setHeaderColor("#06140f");
    tg.setBackgroundColor("#06140f");
  }
}

const page = document.getElementById("page");
const dialog = document.getElementById("dialog");
const toastBox = document.getElementById("toast");
const state = { tab: "home", meta: null, projectId: null, logKind: "", logProject: "", shown: "" };

// ---------- helpers ----------

async function api(method, path, body) {
  if (!tg || !tg.initData) throw new Error("Відкрий панель кнопкою «Панель» у Telegram-боті.");
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json", "X-Telegram-Init-Data": tg ? tg.initData : "" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    throw new Error("Немає зв'язку з ботом");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    // The tunnel answers for a stopped bot, with a page of its own instead of JSON.
    throw new Error(data.error || (response.status >= 500 ? "Бот не відповідає. Перевір, чи він запущений." : `Помилка ${response.status}`));
  }
  return data;
}

/** Text always goes through textContent, so nothing that came from a news source can run as code. */
function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) node.append(child);
  }
  return node;
}

function toast(text, isError) {
  toastBox.textContent = text;
  toastBox.className = isError ? "show error" : "show";
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { toastBox.className = ""; }, isError ? TOAST_MS * 2 : TOAST_MS);
}

/** Runs an action, reports its failure and reloads the page, so controls show what is really saved. */
async function act(fn, success) {
  try {
    const result = await fn();
    if (success) toast(success);
    await render(true);
    return result;
  } catch (e) {
    toast(e.message, true);
    await render(true);
    return undefined;
  }
}

function confirmAction(text) {
  if (tg && tg.isVersionAtLeast("6.2")) {
    return new Promise((resolve) => tg.showConfirm(text, resolve));
  }
  return Promise.resolve(window.confirm(text));
}

function openLink(url) {
  if (tg) tg.openLink(url);
  else window.open(url, "_blank", "noopener");
}

/** Addresses come from news sources, so a `javascript:` one must never become a link. */
function isWebLink(url) {
  return /^https?:\/\//i.test(url || "");
}

function webLink(url, ...children) {
  return el("a", { href: url, onclick: (e) => { e.preventDefault(); openLink(url); } }, ...children);
}

function plural(n, one, few, many) {
  const a = n % 10, b = n % 100;
  if (a === 1 && b !== 11) return `${n} ${one}`;
  return `${n} ${a >= 2 && a <= 4 && !(b >= 12 && b <= 14) ? few : many}`;
}

function firstLine(html) {
  const doc = new DOMParser().parseFromString(html, "text/html");
  return (doc.body.textContent || "").trim().split("\n")[0];
}

/** Rebuilds a post from Telegram's safe subset of HTML. Anything else stays as plain text. */
function richText(html) {
  const allowed = new Set(["B", "STRONG", "I", "EM", "U", "S", "CODE", "BLOCKQUOTE"]);
  const copy = (source, target) => {
    for (const node of source.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        target.append(node.textContent);
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        if (node.tagName === "A" && isWebLink(node.getAttribute("href"))) {
          const link = webLink(node.getAttribute("href"));
          copy(node, link);
          target.append(link);
        } else if (allowed.has(node.tagName)) {
          const inner = document.createElement(node.tagName);
          copy(node, inner);
          target.append(inner);
        } else {
          copy(node, target);
        }
      }
    }
  };
  const box = el("div", { class: "post-text" });
  copy(new DOMParser().parseFromString(html, "text/html").body, box);
  return box;
}

function row(title, note, ...controls) {
  return el("div", { class: "row" },
    el("div", { class: "grow" }, el("div", {}, title), note ? el("div", { class: "note" }, note) : null),
    controls.length ? el("div", { class: "controls" }, controls) : null);
}

function section(id, title, hint, action, ...rows) {
  return el("section", { id },
    el("div", { class: "head" }, el("h2", {}, title), action || null),
    hint ? el("div", { class: "note hint" }, hint) : null,
    el("div", { class: "card" }, rows));
}

function pageHead(title, subtitle) {
  return [el("h1", {}, title), subtitle ? el("p", { class: "subtitle" }, subtitle) : null];
}

/** Keeps a button disabled until its action ends, so an impatient second click can't repeat it. */
function once(action) {
  return async function () {
    this.disabled = true;
    try {
      await action();
    } finally {
      this.disabled = false;
    }
  };
}

function button(text, onclick, cls) {
  return el("button", { class: `btn ${cls || ""}`, type: "button", onclick: once(onclick) }, text);
}

function iconButton(symbol, title, onclick) {
  return el("button", { class: "icon", type: "button", title, "aria-label": title, onclick: once(onclick) }, symbol);
}

function plainButton(text, title, onclick) {
  return el("button", { class: "btn ghost", type: "button", title, onclick: once(onclick) }, text);
}

function toggle(checked, onchange) {
  const input = el("input", { type: "checkbox", checked, onchange: () => onchange(input.checked) });
  return el("label", { class: "switch" }, input, el("span"));
}

function choice(options, current, onchange) {
  const select = el("select", { onchange: () => onchange(options[select.selectedIndex].value) },
    options.map((o) => el("option", {}, o.label)));
  select.selectedIndex = options.findIndex((o) => JSON.stringify(o.value) === JSON.stringify(current));
  return select;
}

/** A form in a modal window. Resolves with true on the main button. */
function ask(title, body, okText) {
  dialog.replaceChildren(
    el("h2", {}, title),
    ...body,
    el("div", { class: "buttons" },
      button(okText || "Зберегти", () => dialog.close("ok"), "primary"),
      button("Скасувати", () => dialog.close("")),
    ),
  );
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
  });
}

function note(text) {
  return el("div", { class: "note" }, text);
}

// ---------- pages ----------

async function homePage() {
  const [status, projects] = await Promise.all([api("GET", "/api/status"), api("GET", "/api/projects")]);
  const stats = status.stats;
  const pending = stats.pending || 0;
  const open = (id) => { state.projectId = id; go("project"); };
  const openLog = (kind) => { state.logKind = kind; go("log"); };
  const problems = (p) => {
    const broken = p.sources.filter((src) => src.error).length;
    return [
      !p.is_active && "на паузі",
      p.needs_key && "немає API-ключа",
      !p.sources.length && "немає джерел",
      !p.destinations.length && "немає каналів",
      broken && plural(broken, "джерело з помилкою", "джерела з помилкою", "джерел із помилкою"),
    ].filter(Boolean);
  };
  return [
    pageHead("Огляд", "Що відбувається з новинами зараз"),
    el("div", { class: "card status" },
      el("span", { class: status.telegram_reader ? "dot" : "dot warn" }),
      el("div", { class: "grow" },
        el("div", {}, "Бот працює"),
        note(`@${status.bot}` + (status.telegram_reader ? "" : " · Telegram-канали не читаються")))),
    pending ? el("button", { class: "btn primary call", type: "button", onclick: () => go("moderation") },
      `Перевірити ${plural(pending, "пост", "пости", "постів")}`) : null,
    el("div", { class: "stats" },
      [["на модерації", "pending", () => go("moderation")], ["у черзі", "scheduled", () => go("queue")], ["опубліковано", "published", () => openLog("publish")]]
        .map(([label, key, onclick]) => el("button", { class: "card stat", type: "button", onclick }, el("b", {}, String(stats[key] || 0)), note(label)))),
    el("div", { class: "head" }, el("h2", {}, "Проєкти"), button("+ Новий", createProject)),
    projects.length ? projects.map((p) => {
      const details = [
        plural(p.sources.length, "джерело", "джерела", "джерел"),
        plural(p.destinations.length, "канал", "канали", "каналів"),
        p.auto_publish ? "автопублікація" : "модерація",
      ].join(" · ");
      const tags = problems(p);
      return el("div", { class: "card" }, el("button", { class: "row", type: "button", onclick: () => open(p.id) },
        el("div", { class: "grow" }, el("div", {}, p.name), note(details),
          tags.length ? el("div", { class: "tags" }, tags.map((tag) => el("span", { class: "tag" }, tag))) : null)));
    }) : el("div", { class: "empty" }, "Поки немає проєктів. Створи перший."),
  ];
}

async function createProject() {
  const name = el("input", { maxLength: 64, placeholder: "Наприклад: Авто Житомирщина" });
  if (!await ask("Новий проєкт", [name], "Створити") || !name.value.trim()) return;
  const project = await act(() => api("POST", "/api/projects", { name: name.value }));
  if (project) { state.projectId = project.id; go("project"); }
}

const pictures = new Map();  // the page is redrawn often, a picture is downloaded once

/** <img> and <video> can't send the signature header, so files are fetched separately. */
function mediaUrl(path) {
  if (!pictures.has(path)) {
    pictures.set(path, fetch(path, { headers: { "X-Telegram-Init-Data": tg ? tg.initData : "" } })
      .then((r) => (r.ok ? r.blob() : Promise.reject()))
      .then((blob) => URL.createObjectURL(blob)));
  }
  return pictures.get(path);
}

function picture(postId, index, kind) {
  const path = `/api/posts/${postId}/media/${index}`;
  if (kind === "video") {  // up to 50 MB, so it loads only when asked for
    const play = el("button", { class: "video-play", type: "button", onclick: () => {
      play.textContent = "Завантажую...";
      mediaUrl(path).then((url) => {
        play.replaceWith(el("video", { src: url, controls: true, autoplay: true, playsInline: true }));
      }).catch(() => { play.textContent = "Відео недоступне"; });
    } }, "▶ Відео");
    return play;
  }
  const image = el("img", { alt: "" });
  mediaUrl(path).then((url) => { image.src = url; }).catch(() => image.remove());
  return image;
}

function postCard(post) {
  const post_ = `/api/posts/${post.id}`;
  const details = [post.project, post.reader && `від читача: ${post.reader}`, post.published && `в джерелі ${post.published}`, post.only_in && `лише в ${post.only_in}`];
  const plan = async () => {
    const options = [["У чергу за розкладом", "queue"], ["Через годину", "h1"], ["Через 3 години", "h3"], ["Завтра зранку", "tomorrow"]];
    const select = el("select", {}, options.map(([label]) => el("option", {}, label)), el("option", {}, "Свій час"));
    const time = el("input", { placeholder: "18:30 або 31.10 09:00" });
    const body = [select, el("div", { style: "height:8px" }), time, note("Час за Києвом. Вписаний час важливіший за вибір у списку.")];
    if (!await ask("Коли опублікувати?", body, "Запланувати")) return;
    const preset = options[select.selectedIndex];
    const payload = time.value.trim() || !preset ? { time: time.value } : { preset: preset[1] };
    const result = await act(() => api("POST", `${post_}/schedule`, payload));
    if (result) toast(`Заплановано: ${result.when}`);
  };
  const edit = async () => {
    const text = el("textarea", { value: post.text });
    if (!await ask("Редагування поста", [text, note("Теги: <b>жирний</b>, <i>курсив</i>, <a href=\"...\">посилання</a>")])) return;
    await act(() => api("PATCH", post_, { text: text.value }), "Збережено");
  };
  const regenerate = async () => {
    toast("Переписую...");
    const result = await act(() => api("POST", `${post_}/regenerate`));
    if (!result) return;
    if (result.status === "skipped") toast(`ШІ пропустив пост: ${result.error}`);
    else if (result.status === "no_key") toast("Немає API-ключа. Пост повернеться, коли ти його додаси.", true);
    else if (result.error) toast(result.error, true);
    else toast(result.status === "scheduled" ? "Переписано, пост у черзі" : "Переписано");
  };
  return el("div", { class: "card post" },
    el("div", { class: "post-head" },
      note(details.filter(Boolean).join(" · ")),
      isWebLink(post.url) ? webLink(post.url, "Оригінал") : null),
    post.media.length ? el("div", { class: "pictures" }, post.media.map((kind, i) => picture(post.id, i, kind))) : null,
    richText(post.text),
    post.error ? el("div", { class: "post-error" }, `Помилка: ${post.error}`) : null,
    el("div", { class: "actions" },
      button("Опублікувати", () => act(() => api("POST", `${post_}/publish`), "Надсилаю в канал"), "primary"),
      button("Запланувати", plan)),
    el("div", { class: "more" },
      plainButton("Редагувати", "Редагувати", edit),
      plainButton("Переписати", "Переписати заново", regenerate),
      plainButton("Пропустити", "Пропустити", () => act(() => api("POST", `${post_}/skip`), "Пропущено"))));
}

async function moderationPage() {
  const posts = await api("GET", "/api/posts?status=pending");
  return [
    pageHead("Модерація", posts.length ? `Чекають на рішення: ${posts.length}` : ""),
    posts.length ? posts.map(postCard) : el("div", { class: "empty" }, "Нових постів немає. Усе перевірено."),
  ];
}

async function queuePage() {
  const posts = await api("GET", "/api/posts?status=scheduled");
  const remove = async (post) => {
    if (await confirmAction(`Прибрати з черги?\n${firstLine(post.text).slice(0, 120)}`)) {
      await act(() => api("POST", `/api/posts/${post.id}/unschedule`));
    }
  };
  return [
    pageHead("Черга", posts.length ? "Ці пости вийдуть автоматично у вказаний час" : ""),
    posts.length
      ? el("div", { class: "card" }, posts.map((p) => row(firstLine(p.text), `${p.when} · ${p.project}`,
        iconButton("✕", "Прибрати з черги", () => remove(p)))))
      : el("div", { class: "empty" }, "Черга порожня."),
  ];
}

const KIND_LABELS = { publish: "Опубліковано", skip: "Пропущено", error: "Помилка", ready: "Готово", take: "Взято в роботу" };

async function logPage() {
  const kinds = [["", "Усе"], ["skip", "Пропущено"], ["publish", "Опубліковано"], ["error", "Помилки"]];
  const query = `kind=${state.logKind}&project=${state.logProject}`;
  const [projects, events] = await Promise.all([api("GET", "/api/projects"), api("GET", `/api/events?${query}`)]);
  const options = [{ value: "", label: "Усі проєкти" }, ...projects.map((p) => ({ value: String(p.id), label: p.name }))];
  return [
    pageHead("Журнал", "Що бот зробив із кожною новиною і чому"),
    el("div", { class: "segments" }, kinds.map(([kind, label]) =>
      el("button", { type: "button", class: state.logKind === kind ? "on" : "", onclick: () => { state.logKind = kind; render(true); } }, label))),
    choice(options, state.logProject, (value) => { state.logProject = value; render(true); }),
    el("div", { style: "height:8px" }),
    events.length
      ? el("div", { class: "card" }, events.map((e) => {
        const details = [e.when, e.title ? e.reason : "", e.project, e.source].filter(Boolean).join(" · ");
        const line = row(e.title || e.reason, details, isWebLink(e.url) ? webLink(e.url, "↗") : null);
        line.prepend(el("span", { class: `dot ${e.kind}`, title: KIND_LABELS[e.kind] || "" }));
        return line;
      }))
      : el("div", { class: "empty" }, "Тут поки порожньо."),
  ];
}

/** The form keeps what was typed: after a refused save it opens again with the same values. */
async function reportForm(path, meta, report) {
  const parsers = meta.parsers || [];
  const value = report || {
    name: "", url: "", parsers: parsers.slice(0, 1).map((p) => p.value), instruction: "",
    time: "09:00", repeat: "daily", run_date: "", review: true,
  };
  let repeat = value.repeat;
  let review = value.review;
  const chosen = new Set(value.parsers || []);
  let mode = (value.use_parsers ?? (chosen.size > 0 || !report)) && parsers.length ? "parsers" : "url";
  const picked = () => parsers.filter((p) => chosen.has(p.value));
  const readyText = () => picked().map((p) => p.template).join("\n\n");
  const readyName = () => picked().map((p) => p.label).join(" + ").slice(0, 64);
  const name = el("input", { value: value.name || (report ? "" : readyName()), maxLength: 64, placeholder: "Назва розсилки" });
  const url = el("input", { value: chosen.size ? "" : value.url, type: "url", placeholder: "https://... API або сторінка з даними" });
  const text = el("textarea", { value: value.instruction || (report ? "" : readyText()), maxLength: 2000 });
  let filledText = report ? null : text.value;  // what the form wrote itself: the owner's own text is never replaced
  let filledName = report ? null : name.value;
  const refill = () => {
    if (!text.value.trim() || text.value === filledText) text.value = filledText = readyText();
    if (!name.value.trim() || name.value === filledName) name.value = filledName = readyName();
  };
  const about = note("");
  const hints = el("div", { class: "placeholders" });
  const insert = (field) => el("button", { type: "button", title: `{${field.name}}`, onclick: () => {
    text.setRangeText(`{${field.name}}`, text.selectionStart, text.selectionEnd, "end");
    text.focus();
  } }, field.label);
  const picks = el("div", { class: "picks" }, parsers.map((p) => row(p.label, p.description, toggle(chosen.has(p.value), (on) => {
    if (on) chosen.add(p.value);
    else chosen.delete(p.value);
    refill();
    describe();
  }))));
  const modes = el("div", { class: "segments" });
  const describe = () => {
    const ready = mode === "parsers";
    modes.replaceChildren(...[["parsers", "Готові парсери"], ["url", "Своя адреса"]].map(([key, label]) => el("button", {
      type: "button", class: mode === key ? "on" : "", onclick: () => {
        if (key === "url" && text.value === filledText) text.value = filledText = "";
        if (key === "url" && name.value === filledName) name.value = filledName = "";
        mode = key;
        if (key === "parsers") refill();
        describe();
      },
    }, label)));
    picks.hidden = !ready;
    url.hidden = ready;
    about.textContent = ready ? "Можна вибрати кілька. Натисни значення під текстом, щоб вставити його в пост." : "ШІ прочитає адресу й напише пост за цією інструкцією. Потрібен API-ключ.";
    text.placeholder = ready ? "Текст поста зі значеннями" : "Яким має бути пост: що взяти з даних і як подати";
    hints.replaceChildren(...(ready ? picked().flatMap((p) => p.fields).map(insert) : []));
  };
  describe();
  const time = el("input", { value: value.time, type: "time" });
  const day = el("input", { value: value.run_date, type: "date" });
  const dayRow = row("Дата", null, day);
  dayRow.hidden = repeat !== "once";
  const repeats = choice(meta.report_repeats || [{ value: "daily", label: "Щодня" }], repeat, (v) => { repeat = v; dayRow.hidden = v !== "once"; });
  const body = [
    parsers.length ? modes : null, picks, about,
    el("div", { style: "height:8px" }), name,
    el("div", { style: "height:8px" }), url,
    el("div", { style: "height:8px" }), text, hints,
    row("Коли", null, repeats), dayRow, row("О котрій", "Час за Києвом", time),
    row("Спершу на модерацію", "Якщо вимкнено, пост одразу піде в канали", toggle(review, (v) => { review = v; })),
  ].filter(Boolean);
  if (!await ask(report && report.id ? "Розсилка" : "Нова розсилка", body)) return;
  const useParsers = mode === "parsers";
  const form = {
    ...value, name: name.value, url: url.value, instruction: text.value, time: time.value, repeat, run_date: day.value, review,
    parsers: useParsers ? picked().map((p) => p.value) : [], use_parsers: useParsers,
  };
  const saved = await act(() => (value.id ? api("PUT", `${path}/reports/${value.id}`, form) : api("POST", `${path}/reports`, form)), "Збережено");
  if (!saved) await reportForm(path, meta, form);
}

async function projectPage() {
  const [meta, projects] = await Promise.all([api("GET", "/api/status"), api("GET", "/api/projects")]);
  state.meta = meta;
  if (!projects.length) return [pageHead("Проєкт"), el("div", { class: "empty" }, "Створи перший проєкт на сторінці «Огляд».")];
  const p = projects.find((x) => x.id === state.projectId) || projects[0];
  state.projectId = p.id;
  const path = `/api/projects/${p.id}`;
  // The page updates before a running bot restarts, and an older bot must not cost the whole settings page.
  const reports = await api("GET", `${path}/reports`).catch(() => []);
  const save = (fields) => act(() => api("PATCH", path, fields));
  const confirmed = (text, action) => async () => { if (await confirmAction(text)) await action(); };
  const options = projects.map((x) => ({ value: x.id, label: x.name }));
  const sourceAges = [{ value: null, label: `Як у проєкті (${p.max_age_hours} год)` }, ...meta.ages];

  const name = el("input", { value: p.name, maxLength: 64, onchange: () => name.value.trim() && save({ name: name.value }) });
  const addSources = async () => {
    const text = el("textarea", { placeholder: "@channel\nhttps://t.me/channel\nhttps://site.ua" });
    const body = [text, note("Кожне джерело з нового рядка. Лише публічні канали.")];
    if (!await ask("Додати джерела", body, "Додати") || !text.value.trim()) return;
    toast("Перевіряю джерела...");
    const result = await act(() => api("POST", `${path}/sources`, { lines: text.value.split("\n") }));
    if (!result) return;
    const bad = result.report.filter((r) => r.status === "error" || r.status === "limit").map((r) => r.label);
    if (bad.length) toast(bad.join("\n"), true);
    else toast("Джерела додано");
  };
  const addChannel = async () => {
    const field = el("input", { placeholder: "@mychannel" });
    const body = [field, note(`Спершу зроби @${meta.bot} адміністратором каналу з правом публікації. Після підключення бот знову перевірить джерела.`)];
    if (!await ask("Додати канал", body, "Підключити") || !field.value.trim()) return;
    await act(() => api("POST", `${path}/destinations`, { chat: field.value }), "Канал підключено. Перевіряю джерела.");
  };
  const addKey = async () => {
    const field = el("input", { type: "password", placeholder: "AIza... або sk-ant-...", autocomplete: "off" });
    if (!await ask("Додати API-ключ", [field, note("Постачальника визначу сам. Ключ збережеться зашифрованим.")], "Перевірити й зберегти") || !field.value.trim()) return;
    await act(() => api("POST", `${path}/keys`, { key: field.value }), "Ключ збережено");
  };
  const editTemplate = async () => {
    const text = el("textarea", { value: p.template });
    const reset = button("Повернути стандартний", () => { text.value = meta.default_template; });
    if (await ask("Шаблон поста", [text, el("div", { style: "height:8px" }), reset]) && text.value.trim()) await save({ template: text.value });
  };
  const editKeywords = async () => {
    const text = el("textarea", { value: p.keywords, placeholder: "бердичів, житомир, -реклама" });
    const body = [text, note("Через кому. Слово з мінусом виключає новину. Порожньо: усі новини.")];
    if (await ask("Фільтр за словами", body)) await save({ keywords: text.value });
  };
  const previewReport = async (report) => {
    toast("Читаю дані й готую пост...");
    try {
      const { text } = await api("POST", `${path}/reports/${report.id}/preview`);
      toast("Готово");
      await ask("Так виглядатиме пост", [richText(text), note("Це лише перегляд, нічого не надіслано.")], "Зрозуміло");
    } catch (e) {
      toast(e.message, true);
    }
  };
  const reportRow = (r) => row(r.name, `${r.schedule} · ${r.review ? "через модерацію" : "одразу в канали"} · ${r.source}`,
    toggle(r.is_active, (v) => act(() => api("PATCH", `${path}/reports/${r.id}`, { is_active: v }))),
    button("Перевірити", () => previewReport(r)),
    iconButton("➤", "Надіслати зараз", confirmed(`Надіслати «${r.name}» зараз?`, () => act(() => api("POST", `${path}/reports/${r.id}/run`), "Готую пост. Результат буде в Журналі."))),
    iconButton("✎", "Редагувати", () => reportForm(path, meta, r)),
    iconButton("✕", "Видалити", confirmed(`Видалити розсилку «${r.name}»?`, () => act(() => api("DELETE", `${path}/reports/${r.id}`)))));
  const removeProject = async () => {
    if (await confirmAction("Видалити проєкт? Налаштування та історію постів буде стерто.")) {
      state.projectId = null;
      if (state.logProject === String(p.id)) state.logProject = "";
      await act(() => api("DELETE", path));
    }
  };

  const parts = [["general", "Загальне"], ["sources", "Джерела"], ["reports", "Розсилки"], ["channels", "Канали"], ["keys", "Ключі"], ["content", "Вміст"], ["schedule", "Розклад"]];
  return [
    pageHead("Проєкт"),
    choice(options, p.id, (value) => { state.projectId = value; render(true); }),
    el("nav", { class: "chips" }, parts.map(([id, label]) => el("button", { type: "button",
      onclick: () => document.getElementById(id).scrollIntoView({ behavior: "smooth" }) }, label))),
    section("general", "Загальне", null, null,
      row("Назва", null, name),
      row("Проєкт увімкнено", "Вимкнений проєкт не збирає новини", toggle(p.is_active, (v) => save({ is_active: v }))),
      row("Автопублікація", "Якщо вимкнено, пост спершу проходить модерацію", toggle(p.auto_publish, (v) => save({ auto_publish: v }))),
      row("Модель", p.needs_key ? "Для цієї моделі немає ключа" : null,
        choice(meta.models.map((m) => ({ value: m.id, label: m.label })), p.model, (v) => save({ model: v })))),
    section("sources", `Джерела (${p.sources.length}/${meta.limits.sources})`, "Звідки бот бере новини. Час біля джерела показує, наскільки свіжі новини з нього брати.", button("+ Додати", addSources),
      p.sources.length ? p.sources.map((src) => row(src.title, src.error || (src.kind === "telegram" ? `@${src.ref}` : src.ref),
        choice(sourceAges, src.max_age_hours, (v) => act(() => api("PATCH", `${path}/sources/${src.id}`, { max_age_hours: v }))),
        iconButton("✕", "Видалити", confirmed(`Видалити джерело «${src.title}»?`, () => act(() => api("DELETE", `${path}/sources/${src.id}`))))))
        : row("Поки порожньо", "Додай Telegram-канали, сайти або RSS")),
    section("reports", `Розсилки за розкладом (${reports.length}/${meta.limits.reports || 10})`, "У вказаний час бот збирає дані готовим парсером або з твоєї адреси й публікує пост, наприклад ціни на пальне щоранку.", button("+ Додати", () => reportForm(path, meta)),
      reports.length ? reports.map(reportRow) : row("Поки немає розсилок", "Додай першу: є готовий парсер цін на пальне")),
    section("channels", `Канали публікації (${p.destinations.length}/${meta.limits.destinations})`, "Куди виходять готові пости.", button("+ Додати", addChannel),
      p.destinations.length ? p.destinations.map((d) => row(d.title, null,
        iconButton("↻", "Знову перевірити джерела", () => act(() => api("POST", `${path}/destinations/${d.id}/rescan`), "Перевіряю джерела. Результат буде в Журналі.")),
        iconButton("✕", "Видалити", confirmed(`Відключити канал «${d.title}»?`, () => act(() => api("DELETE", `${path}/destinations/${d.id}`))))))
        : row("Поки нікуди", "Додай канал для публікації")),
    section("keys", "API-ключі", "Потрібні, щоб ШІ переписував новини.", button("+ Додати", addKey),
      Object.entries(meta.providers).map(([id, label]) => row(label, p.keys[id] ? "Збережено зашифрованим" : "Немає",
        p.keys[id] ? iconButton("✕", "Видалити ключ", confirmed(`Видалити ключ ${label}?`, () => act(() => api("DELETE", `${path}/keys/${id}`)))) : null))),
    section("content", "Вміст", "Які новини беруться і як ШІ їх пише.", null,
      row("Шаблон поста", p.template.split("\n")[0].slice(0, 70), button("Змінити", editTemplate)),
      row("Фільтр за словами", p.keywords.slice(0, 70) || "Усі новини", button("Змінити", editKeywords)),
      row("Актуальність новин", "Бот бере лише опубліковане за цей час. Для окремого джерела можна задати свій час", choice(meta.ages, p.max_age_hours, (v) => save({ max_age_hours: v })))),
    section("schedule", "Розклад", "Коли і як виходять пости.", null,
      row("Інтервал між постами", "Мінімальна пауза між двома постами", choice(meta.intervals, p.post_interval, (v) => save({ post_interval: v }))),
      row("Вікно публікацій", `У цей час виходять пости, решта чекає · ${meta.timezone}`, choice(meta.windows, p.window, (v) => save({ window: v }))),
      row("Без звуку", "Підписники не отримають сповіщення", toggle(p.silent, (v) => save({ silent: v }))),
      row("Прев'ю посилань", "Картка посилання під постом", toggle(p.link_preview, (v) => save({ link_preview: v })))),
    el("div", { style: "height:28px" }),
    button("Видалити проєкт", removeProject, "danger"),
  ];
}

// ---------- shell ----------

const ICONS = {
  home: '<path d="M4 11l8-7 8 7v9a1 1 0 0 1-1 1h-4v-6H9v6H5a1 1 0 0 1-1-1z"/>',
  moderation: '<path d="M4 5h16v11H9l-5 4z"/>',
  queue: '<rect x="4" y="5" width="16" height="16" rx="2"/><path d="M4 10h16M9 3v4M15 3v4"/>',
  log: '<path d="M4 12a8 8 0 1 0 2.4-5.7L4 8.5M4 4v4.5h4.5M12 8v4l3 2"/>',
  project: '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>',
};
const PAGES = {
  home: ["Огляд", homePage],
  moderation: ["Модерація", moderationPage],
  queue: ["Черга", queuePage],
  log: ["Журнал", logPage],
  project: ["Проєкт", projectPage],
};

function drawTabs(pending) {
  document.getElementById("tabs").replaceChildren(...Object.entries(PAGES).map(([key, [label]]) => {
    const tab = el("button", { type: "button", class: state.tab === key ? "on" : "", onclick: () => go(key) });
    tab.innerHTML = `<svg viewBox="0 0 24 24">${ICONS[key]}</svg>`;  // constant markup from ICONS
    tab.append(label);
    if (key === "moderation" && pending) tab.append(el("span", { class: "badge" }, String(pending)));
    return tab;
  }));
}

function go(tab) {
  state.tab = tab;
  state.shown = "";
  window.scrollTo(0, 0);
  render(true);
}

let rendering = 0;

/** `force` redraws at once. A periodic refresh redraws only if the data changed and nobody is typing. */
async function render(force) {
  const ticket = ++rendering;
  const tab = state.tab;
  try {
    const nodes = await PAGES[tab][1]();
    if (ticket !== rendering || tab !== state.tab) return;
    const content = nodes.flat(Infinity).filter(Boolean);
    const scratch = el("div", {}, content);
    const fingerprint = scratch.textContent;
    if (force || fingerprint !== state.shown) {
      const y = window.scrollY;
      page.replaceChildren(...scratch.childNodes);
      state.shown = fingerprint;
      window.scrollTo(0, y);
    }
  } catch (e) {
    if (ticket === rendering) {
      page.replaceChildren(el("h1", {}, PAGES[tab][0]), el("div", { class: "empty" }, e.message));
      state.shown = "";
    }
  }
  api("GET", "/api/status").then((status) => drawTabs(status.stats.pending || 0)).catch(() => drawTabs(0));
}

drawTabs(0);
page.replaceChildren(el("div", { class: "empty" }, "Завантажую..."));
render(true);
setInterval(() => {
  const busy = dialog.open || state.tab === "project" || ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName);
  if (!busy && !document.hidden) render(false);
}, REFRESH_MS);
