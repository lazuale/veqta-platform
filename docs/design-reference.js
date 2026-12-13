import { decorateIcons, installIconTokens } from "../portal/static/portal/icons.js";

const demoNow = "2026-12-13T12:00";
const states = {
  new: ["Новая", "bg-secondary-subtle text-secondary-emphasis"],
  active: ["В работе", "bg-primary-subtle text-primary-emphasis"],
  waiting: ["Ожидание", "bg-warning-subtle text-warning-emphasis"],
  done: ["Завершена", "bg-success-subtle text-success-emphasis"],
  cancelled: ["Отменена", "bg-secondary-subtle text-secondary-emphasis"],
};
const people = { mine: "Мария Лебедева", oleg: "Олег Смирнов", irina: "Ирина Новикова", unassigned: "Не назначен" };
const departments = { analysis: "Аналитики", dispatch: "Диспетчеры", accounting: "Учёт ГСМ" };
const tasks = [
  {
    id: 248, title: "Сверить путевые листы за ноябрь", state: "waiting", owner: "mine", department: "analysis",
    due: "2026-12-14T10:00", source: "Общая почта · 10 декабря, 08:40",
    origin: "Сверить расхождения по СЗ-1207 и подтвердить исправления с участками.",
    document: [116, 1], participants: "Олег Смирнов · Диспетчеры",
    history: [
      ["11 дек., 18:00", "Переведена в ожидание ответов"],
      ["11 дек., 09:00", "Мария Лебедева зарегистрировала и приняла задачу"],
    ],
  },
  {
    id: 246, title: "Подготовить сводку по ГСМ", state: "active", owner: "mine", department: "analysis",
    due: "2026-12-13T16:00", source: "Регулярная работа · дневная сводка",
    history: [["13 дек., 08:15", "Мария Лебедева приняла задачу"]],
  },
  {
    id: 245, title: "Проверить комплект актов по участку", state: "new", owner: "unassigned",
    due: "2026-12-14T15:00", source: "Поручение · проверка комплекта актов",
    history: [["12 дек., 15:10", "Задача зарегистрирована"]],
  },
  {
    id: 242, title: "Уточнить расхождение в суточном отчёте", state: "active", owner: "oleg", department: "dispatch",
    due: "2026-12-12T11:00", source: "Поручение · расхождение в отчёте за смену",
    history: [["12 дек., 08:20", "Олег Смирнов принял задачу"]],
  },
  {
    id: 239, title: "Уточнить реквизиты путевых листов", state: "done", owner: "irina", department: "accounting",
    due: "2026-12-11T12:00", source: "Служебная записка · СЗ-1207", document: [116, 1],
    result: "Реквизиты сверены. Уточнения внесены в реестр.",
    history: [["11 дек., 10:50", "Ирина Новикова зафиксировала результат"]],
  },
];
const documents = [
  {
    id: 116, title: "СЗ-1207 об исправлении ПЛ", type: "Служебная записка",
    versions: [
      { file: "СЗ-1207.pdf", date: "11 дек. 2026" },
      { file: "СЗ-1207 — уточнение.pdf", date: "12 дек. 2026" },
    ],
  },
  {
    id: 115, title: "Акт передачи путевых листов в архив", type: "Акт",
    versions: [{ file: "Акт передачи ПЛ.pdf", date: "10 дек. 2026" }],
  },
];

const screens = Array.from(document.querySelectorAll("[data-screen]"));
const navigation = document.querySelectorAll("[data-section]");
const taskFilters = document.getElementById("task-filters");
const documentFilters = document.getElementById("document-filters");
const newTask = document.getElementById("new-task-form");
const titleInput = document.getElementById("new-task-title");
const documentOption = document.getElementById("document-option");
const clearDocument = document.getElementById("clear-document");
const feedback = document.getElementById("demo-feedback");
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC",
});
let nextFeedback = "";
let currentTask = null;
const claimTask = document.getElementById("claim-task");
const completeTask = document.getElementById("complete-task-form");
const resultInput = document.getElementById("complete-task-result");

function setText(id, value) {
  document.getElementById(id).textContent = value;
}

function number(id) {
  return String(id).padStart(4, "0");
}

function taskNumber(task) {
  return "№ " + number(task.id);
}

function dateLabel(value) {
  return dateFormat.format(new Date(value + "Z"));
}

function documentUrl([id, version]) {
  return "#document/" + id + "?version=" + version;
}

function linkedVersion([id, version]) {
  const record = documents.find(item => item.id === id);
  return record.title + " · редакция " + version;
}

function isOpen(task) {
  return ["new", "active", "waiting"].includes(task.state);
}

function isOverdue(task) {
  return isOpen(task) && task.due < demoNow;
}

function stateMatches(task, state) {
  if (state === "open") return isOpen(task);
  if (state === "overdue") return isOverdue(task);
  return !state || task.state === state;
}

function queryMatches(search, label) {
  return !search || label.toLocaleLowerCase("ru").includes(search.toLocaleLowerCase("ru"));
}

function setTaskState(badge, state) {
  const [label, colors] = states[state];
  badge.className = "badge rounded-pill " + colors;
  badge.textContent = label;
}

function element(tag, classes, label) {
  const node = document.createElement(tag);
  node.className = classes;
  node.textContent = label;
  return node;
}

function drilldownLink(fragment, label, detail) {
  const link = element("a", "list-group-item list-group-item-action p-3", "");
  link.href = fragment;
  link.append(element("span", "d-block fw-semibold", label));
  link.append(element("span", "d-block small text-body-secondary mt-1", detail));
  return link;
}

function renderTaskList(params) {
  const search = params.get("q") || "";
  const state = params.get("state") || "";
  const owner = params.get("owner") || "";
  const department = params.get("department") || "";
  taskFilters.elements.q.value = search;
  taskFilters.elements.state.value = state;
  taskFilters.elements.owner.value = owner;
  taskFilters.elements.department.value = department;
  const filtered = tasks.filter(task =>
    stateMatches(task, state) && (!owner || task.owner === owner)
    && (!department || task.department === department)
    && queryMatches(search, taskNumber(task) + " " + task.title)
  );
  const template = document.getElementById("task-row-template");
  const rows = filtered.map(task => {
    const row = template.content.cloneNode(true);
    row.querySelector("[data-number]").textContent = taskNumber(task);
    const link = row.querySelector("a");
    link.href = "#task/" + task.id;
    link.textContent = task.title;
    setTaskState(row.querySelector(".badge"), task.state);
    row.querySelector("[data-person]").textContent = people[task.owner];
    const due = row.querySelector("[data-due]");
    due.append(element("span", isOverdue(task) ? "text-danger fw-semibold" : "", dateLabel(task.due)));
    if (isOverdue(task)) due.append(element("small", "d-block text-danger", "Просрочен"));
    return row;
  });
  document.getElementById("task-rows").replaceChildren(...rows);
  document.getElementById("task-results").hidden = !filtered.length;
  document.getElementById("task-empty").hidden = Boolean(filtered.length);
  setText("task-count", "Найдено: " + filtered.length);
}

function renderDocumentList(params) {
  const search = params.get("q") || "";
  documentFilters.elements.q.value = search;
  const filtered = documents.filter(record => queryMatches(search, "ДОК-" + number(record.id) + " " + record.title));
  const template = document.getElementById("document-row-template");
  const rows = filtered.map(record => {
    const row = template.content.cloneNode(true);
    row.querySelector("[data-number]").textContent = "ДОК-" + number(record.id);
    const link = row.querySelector("a");
    link.href = documentUrl([record.id, record.versions.length]);
    link.textContent = record.title;
    row.querySelector("[data-type]").textContent = record.type;
    row.querySelector("[data-version]").textContent = record.versions.length;
    row.querySelector("[data-date]").textContent = record.versions.at(-1).date;
    return row;
  });
  document.getElementById("document-rows").replaceChildren(...rows);
  document.getElementById("document-results").hidden = !filtered.length;
  document.getElementById("document-empty").hidden = Boolean(filtered.length);
  setText("document-count", "Найдено: " + filtered.length);
}

function renderTask(task) {
  currentTask = task;
  claimTask.hidden = !isOpen(task) || task.owner === "mine";
  claimTask.textContent = task.owner === "unassigned" ? "Взять в работу" : "Взять на себя";
  completeTask.hidden = task.owner !== "mine" || task.state !== "active";
  completeTask.reset();
  resultInput.setCustomValidity("");
  const badge = document.createElement("span");
  setTaskState(badge, task.state);
  document.getElementById("task-detail-meta").replaceChildren(
    element("span", "small text-body-secondary", taskNumber(task)), badge,
  );
  setText("task-title", task.title);
  setText("task-source", task.source);
  setText("task-note", task.origin || "");
  document.getElementById("task-note").hidden = !task.origin;
  const documentBlock = document.getElementById("task-document");
  documentBlock.hidden = !task.document;
  if (task.document) {
    const link = document.getElementById("task-document-link");
    link.href = documentUrl(task.document);
    link.textContent = linkedVersion(task.document);
  }
  document.getElementById("outgoing-list").hidden = task.id !== 248;
  document.getElementById("no-outgoing").hidden = task.id === 248;
  setText("task-assignee", people[task.owner]);
  setText("task-participants", task.participants || "Без участников");
  setText("task-due", dateLabel(task.due) + (isOverdue(task) ? " · просрочен" : ""));
  setText("task-result", task.result || "Результат ещё не зафиксирован.");
  const history = task.history.map(([date, action]) => {
    const item = element("li", "mb-2", action);
    item.prepend(element("span", "small text-body-secondary d-block", date));
    return item;
  });
  document.getElementById("task-history").replaceChildren(...history);
}

function renderDocument(record, params) {
  const selected = Number(params.get("version")) || record.versions.length;
  const version = record.versions[selected - 1];
  if (!version) return false;
  setText("document-meta", "ДОК-" + number(record.id) + " · " + record.type);
  setText("document-title", record.title);
  setText("version-file", version.file);
  setText("version-date", version.date);
  const links = record.versions.map((item, index) => {
    const versionNumber = index + 1;
    const label = versionNumber === record.versions.length ? " · актуальная" : "";
    const link = drilldownLink(documentUrl([record.id, versionNumber]), "Редакция " + versionNumber + label, item.file + " · " + item.date);
    if (versionNumber === selected) {
      link.setAttribute("aria-current", "true");
      link.classList.add("bg-primary-subtle");
    }
    return link;
  });
  document.getElementById("document-versions").replaceChildren(...links);
  const linked = tasks.filter(task => task.document?.[0] === record.id);
  document.getElementById("document-tasks").replaceChildren(...linked.map(task => drilldownLink(
    "#task/" + task.id, task.title, taskNumber(task) + " · " + states[task.state][0] + " · редакция " + task.document[1],
  )));
  document.getElementById("no-linked-tasks").hidden = Boolean(linked.length);
  return true;
}

function renderOverview() {
  const open = tasks.filter(isOpen);
  const summaries = [
    ["Незавершённые", open.length, "#tasks?state=open"],
    ["В работе", open.filter(task => task.state === "active").length, "#tasks?state=active"],
    ["В ожидании", open.filter(task => task.state === "waiting").length, "#tasks?state=waiting"],
    ["Просроченные", open.filter(isOverdue).length, "#tasks?state=overdue", "text-danger"],
    ["Без ответа в срок", 1, "#task/248?focus=requests", "text-danger"],
  ];
  const template = document.getElementById("metric-template");
  document.getElementById("overview-metrics").replaceChildren(...summaries.map(([label, count, url, color]) => {
    const tile = template.content.cloneNode(true);
    tile.querySelector("a").href = url;
    tile.querySelector("[data-label]").textContent = label;
    const value = tile.querySelector("[data-value]");
    value.textContent = count;
    if (color) value.classList.add(color);
    return tile;
  }));
  const breakdown = Object.entries(departments).map(([department, label]) => {
    const group = open.filter(task => task.department === department);
    const owners = [...new Set(group.map(task => people[task.owner]))];
    const detail = group.length ? group.length + " · " + owners.join(", ") : "0 незавершённых";
    return drilldownLink("#tasks?state=open&department=" + department, label, detail);
  });
  const unassigned = open.filter(task => task.owner === "unassigned").length;
  document.getElementById("department-summary").replaceChildren(
    ...breakdown, drilldownLink("#tasks?state=open&owner=unassigned", "Без ответственного", String(unassigned)),
  );
}

function navigate(hash, message = "") {
  nextFeedback = message;
  if (location.hash === hash) render(true);
  else location.hash = hash;
}

function render(moveFocus) {
  if (location.hash === "#main") return;
  const [path, search] = location.hash.slice(1).split("?");
  const [screen, id] = (path || "workspace").split("/");
  const params = new URLSearchParams(search);
  let name = screen;
  if (screen === "task") {
    const task = tasks.find(record => record.id === Number(id));
    if (task) renderTask(task);
    else name = "missing";
  } else if (screen === "document") {
    const record = documents.find(item => item.id === Number(id));
    if (!record || !renderDocument(record, params)) name = "missing";
  } else if (screen === "document-new") {
    document.getElementById("cancel-document").href = params.has("for-task") ? "#task-new" : "#documents";
  } else if (screen === "tasks") {
    renderTaskList(params);
  } else if (screen === "documents") {
    renderDocumentList(params);
  } else if (screen === "overview") {
    renderOverview();
  } else if (screen === "workspace") {
    setText("my-open", tasks.filter(task => task.owner === "mine" && isOpen(task)).length);
    setText("my-waiting", tasks.filter(task => task.owner === "mine" && task.state === "waiting").length);
    setText("free-count", tasks.filter(task => task.state === "new" && task.owner === "unassigned").length);
    const attention = tasks.filter(task => task.owner === "mine" && isOpen(task));
    const links = attention.map(task => drilldownLink("#task/" + task.id, task.title,
      taskNumber(task) + " · " + states[task.state][0] + " · срок " + dateLabel(task.due)));
    document.getElementById("attention-list").replaceChildren(...(links.length ? links : [element("p", "p-3 mb-0 text-body-secondary", "Нет незавершённых собственных задач. Откройте общую очередь.")]));
  }

  const current = screens.find(section => section.dataset.screen === name)
    || screens.find(section => section.dataset.screen === "missing");
  for (const section of screens) section.hidden = section !== current;
  const currentSection = { task: "tasks", "task-new": "tasks", document: "documents", "document-new": "documents" }[name] || name;
  for (const link of navigation) {
    const active = link.dataset.section === currentSection;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  feedback.textContent = nextFeedback;
  feedback.hidden = !nextFeedback;
  nextFeedback = "";
  const heading = current.querySelector("h1");
  document.title = "VEQTA · " + heading.textContent;
  if (moveFocus) {
    const target = name === "task" && params.get("focus") === "requests" && id === "248"
      ? document.getElementById("requests") : heading;
    target.focus({preventScroll: true});
    if (target === heading) window.scrollTo(0, 0);
    else target.scrollIntoView({block: "start"});
  }
}

function registerFilters(form, screen) {
  form.addEventListener("submit", event => {
    event.preventDefault();
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
      if (value.trim()) params.set(key, value.trim());
    }
    navigate("#" + screen + (params.size ? "?" + params : ""));
  });
}

function selectDocument(reference) {
  document.getElementById("new-task-document").value = reference ? reference.join("/") : "";
  setText("selected-document", reference ? linkedVersion(reference) : "Документ не выбран.");
  clearDocument.hidden = !reference;
}
clearDocument.addEventListener("click", () => selectDocument(null));

document.getElementById("choose-document").addEventListener("show.bs.modal", () => {
  const options = documents.flatMap(record => record.versions.map((version, index) => {
    const reference = [record.id, index + 1];
    return new Option(linkedVersion(reference), reference.join("/"));
  }));
  documentOption.replaceChildren(...options);
  const selected = document.getElementById("new-task-document").value;
  if (selected) documentOption.value = selected;
});

document.getElementById("choose-document-form").addEventListener("submit", event => {
  event.preventDefault();
  selectDocument(documentOption.value.split("/").map(Number));
  bootstrap.Modal.getInstance(event.currentTarget.closest(".modal")).hide();
});

claimTask.addEventListener("click", () => {
  if (!currentTask || !isOpen(currentTask) || currentTask.owner === "mine") return;
  const previous = currentTask.owner;
  currentTask.owner = "mine";
  currentTask.department = "analysis";
  if (currentTask.state === "new") currentTask.state = "active";
  currentTask.history.unshift(["13 дек., 12:00", previous === "unassigned" ? "Мария Лебедева приняла задачу" : "Ответственный изменён: " + people[previous] + " → Мария Лебедева"]);
  navigate("#task/" + currentTask.id, "Задача принята. Плановый срок сохранён.");
});

resultInput.addEventListener("input", () => resultInput.setCustomValidity(""));
completeTask.addEventListener("submit", event => {
  event.preventDefault();
  if (!currentTask || currentTask.owner !== "mine" || currentTask.state !== "active") return;
  const result = resultInput.value.trim();
  if (!result) {
    resultInput.setCustomValidity("Укажите фактический результат.");
    resultInput.reportValidity();
    return;
  }
  currentTask.result = result;
  currentTask.state = "done";
  currentTask.history.unshift(["13 дек., 12:00", "Мария Лебедева завершила задачу"]);
  navigate("#task/" + currentTask.id, "Результат сохранён. Задача завершена.");
});

newTask.addEventListener("submit", event => {
  event.preventDefault();
  const values = new FormData(newTask);
  const title = values.get("title").trim();
  if (!title) {
    titleInput.classList.add("is-invalid");
    titleInput.setAttribute("aria-invalid", "true");
    titleInput.setAttribute("aria-describedby", "invalid-title");
    titleInput.focus();
    return;
  }
  const task = {
    id: tasks[0].id + 1, title, state: "active", owner: "mine", department: "analysis",
    due: values.get("due"), source: values.get("source"), origin: values.get("origin").trim(),
    document: values.get("document") ? values.get("document").split("/").map(Number) : null,
    history: [["13 дек., 12:00", "Мария Лебедева зарегистрировала и приняла задачу"]],
  };
  tasks.unshift(task);
  newTask.reset();
  selectDocument(null);
  navigate("#task/" + task.id, "Задача зарегистрирована. Ответственный — Мария Лебедева.");
});

titleInput.addEventListener("input", () => {
  titleInput.classList.remove("is-invalid");
  titleInput.removeAttribute("aria-invalid");
  titleInput.removeAttribute("aria-describedby");
});

document.getElementById("new-document-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = new FormData(form);
  const record = {
    id: documents[0].id + 1, title: values.get("title").trim(), type: values.get("type"),
    versions: [{ file: values.get("file").name, date: "13 дек. 2026" }],
  };
  documents.unshift(record);
  form.reset();
  if (location.hash.includes("?for-task")) {
    selectDocument([record.id, 1]);
    navigate("#task-new", "Документ зарегистрирован и выбран как основание.");
  } else {
    navigate(documentUrl([record.id, 1]), "Документ зарегистрирован.");
  }
});

document.addEventListener("click", event => {
  const link = event.target.closest("a[href^='#']");
  const activePanel = link?.closest(".offcanvas[aria-modal='true'], .offcanvas-lg[aria-modal='true']");
  if (!activePanel) return;
  event.preventDefault();
  activePanel.addEventListener("hidden.bs.offcanvas", () => navigate(link.hash), { once: true });
  bootstrap.Offcanvas.getInstance(activePanel).hide();
});

registerFilters(taskFilters, "tasks");
registerFilters(documentFilters, "documents");
installIconTokens();
decorateIcons();
window.addEventListener("hashchange", () => render(true));
render(false);
