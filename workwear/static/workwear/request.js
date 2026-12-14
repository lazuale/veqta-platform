import { connectPicker } from "./picker.js";

const root = document.getElementById("workwear-request");
const element = id => document.getElementById(id);
const state = JSON.parse(element("request-state").textContent);
const editable = root.hasAttribute("data-editable");
const catalog = new Map(state.catalog.map(item => [item.id, item]));
const selected = new Set();
const warnings = new Map();
const checkedPairs = new Set();
let members = restoreMembers(state);
let version = state.version;
let memberPage = Number(root.dataset.currentPage);
let currentEmployee = null;
let busy = false;
let stale = false;
let repeatCheck = null;
let repeatQueued = false;

const csrf = element("request-csrf").elements.csrfmiddlewaretoken.value;
const recordPayload = () => [...members.values()].map(member => ({
    employee_id: member.employee_id,
    item_ids: member.assignments.map(item => item.item_id).sort((a, b) => a - b),
}));
const signature = payload => JSON.stringify([...payload].sort((a, b) => a.employee_id - b.employee_id));
let savedPayload = signature(recordPayload());
let dirty = false;
const pairKey = (employee, item) => employee + ":" + item;
const repeatsOnly = () => element("member-filter")?.value === "repeat";

function restoreMembers(display) {
    const snapshots = display.snapshots.map(([item_id, name, category, validity_days]) => ({
        item_id, name, category, validity_days,
    }));
    return new Map(display.members.map(member => [
        member.employee_id, { ...member, assignments: member.assignments.map(index => snapshots[index]) },
    ]));
}

async function refreshComposition() {
    let display;
    try {
        display = await json(root.dataset.requestApi + "?view=composition");
    } catch {
        throw new Error("Не удалось прочитать сохранённый состав.");
    }
    if (display.version !== version) throw new Error("Появилась более новая версия заявки.");
    members = restoreMembers(display);
}

function report(message, origin = root) {
    const alert = (origin.closest(".modal") || root).querySelector("[data-action-error]");
    alert.textContent = message;
    alert.hidden = !message;
}

function toast(message) {
    element("request-toast-message").textContent = message;
    bootstrap.Toast.getOrCreateInstance(element("request-toast")).show();
}

async function json(url, { method = "GET", data, signal } = {}) {
    const options = { method, signal };
    if (data !== undefined) {
        options.headers = { "Content-Type": "application/json", "X-CSRFToken": csrf };
        options.body = JSON.stringify(data);
    }
    let response;
    const fallback = method === "GET" ? "Не удалось получить данные. Повторите запрос."
        : "Сервер не подтвердил операцию. Проверьте соединение и повторите запрос.";
    try {
        response = await fetch(url, options);
    } catch (error) {
        if (error.name === "AbortError") throw error;
        throw new Error(fallback);
    }
    const result = await response.json().catch(() => null);
    if (!response.ok || !result) {
        const message = result?.error?.message || fallback;
        const error = new Error(message);
        error.code = result?.error?.code;
        throw error;
    }
    return result;
}

function hasRepeat(member) {
    return member.assignments.some(item => warnings.has(pairKey(member.employee_id, item.item_id)));
}

function incompleteRepeatFilter() {
    return repeatsOnly() && [...members.values()].some(member =>
        member.assignments.some(item => !checkedPairs.has(pairKey(member.employee_id, item.item_id)))
    );
}

function updateWarnings() {
    for (const row of element("member-rows").rows) {
        const member = members.get(Number(row.dataset.memberId));
        row.querySelector("[data-member-repeat]").hidden = !hasRepeat(member);
    }
}

function normalize(text) {
    return text.trim().toLocaleLowerCase("ru").replaceAll("ё", "е");
}

function filteredMembers() {
    const query = normalize(element("member-query").value);
    const filter = element("member-filter").value;
    return [...members.values()].filter(member =>
        (!query || normalize(member.full_name).includes(query) || normalize(member.personnel_number).includes(query))
        && (filter !== "empty" || !member.assignments.length)
        && (filter !== "selected" || selected.has(member.employee_id))
        && (filter !== "repeat" || hasRepeat(member))
    );
}

function visibleMembers() {
    return [...element("member-rows").rows].map(row => members.get(Number(row.dataset.memberId)));
}

function renderSelection() {
    if (!editable) return;
    const visible = visibleMembers();
    const pageSelection = element("select-page");
    let count = 0;
    for (const row of element("member-rows").rows) {
        const checked = selected.has(Number(row.dataset.memberId));
        row.querySelector("[data-select-member]").checked = checked;
        if (checked) count++;
    }
    pageSelection.disabled = visible.length === 0;
    pageSelection.checked = visible.length > 0 && count === visible.length;
    pageSelection.indeterminate = count > 0 && count < visible.length;
    element("selection-total").textContent = "Выбрано: " + selected.size;
    for (const id of ["clear-selection", "open-assignment", "open-removal"]) {
        const control = element(id);
        if (control) control.disabled = !selected.size || busy || stale;
    }
    element("select-filtered").disabled = incompleteRepeatFilter();
    element("save-draft").disabled = busy || stale || !dirty;
    element("draft-status").textContent = stale ? "Загрузите актуальную версию заявки"
        : dirty ? "Есть несохранённые изменения" : "Состав сохранён";
}

function renderRows() {
    const filtered = filteredMembers();
    const pages = Math.max(1, Math.ceil(filtered.length / state.page_size));
    memberPage = Math.min(memberPage, pages);
    const start = (memberPage - 1) * state.page_size;
    const rows = document.createDocumentFragment();
    for (const member of filtered.slice(start, start + state.page_size)) {
        const row = element("member-row-template").content.firstElementChild.cloneNode(true);
        row.dataset.memberId = member.employee_id;
        row.querySelector("[data-select-member]").setAttribute("aria-label", "Выбрать " + member.full_name);
        row.querySelector("[data-member-detail]").textContent = member.full_name;
        row.querySelector("[data-local-member]").hidden = !!member.id;
        row.querySelector("[data-member-number]").textContent = member.personnel_number;
        row.querySelector("[data-member-position]").textContent = member.position_name || "—";
        row.querySelector("[data-member-assignment-count]").textContent = member.assignments.length;
        const first = member.assignments[0];
        row.querySelector("[data-member-assignment-summary]").textContent = first
            ? (first.name || catalog.get(first.item_id)?.name || "")
                + (member.assignments.length > 1 ? " и ещё " + (member.assignments.length - 1) : "")
            : "";
        rows.append(row);
    }
    element("member-rows").replaceChildren(rows);
    element("member-table").hidden = filtered.length === 0;
    element("member-total").textContent = "Сотрудников: " + members.size;
    const empty = element("member-empty");
    empty.hidden = filtered.length !== 0;
    empty.textContent = incompleteRepeatFilter() ? "Проверка ещё не охватила весь состав."
        : members.size ? "По заданным условиям сотрудники не найдены." : "В заявке пока нет сотрудников.";
    element("member-previous").disabled = memberPage === 1;
    element("member-next").disabled = memberPage >= pages;
    element("member-page").textContent = "Страница " + memberPage + " из " + pages;
    renderSelection();
    updateWarnings();
}

function repeatPairs(people) {
    return people.flatMap(member => member.assignments.map(item => ({
        employee_id: member.employee_id, item_id: item.item_id,
    })));
}

async function scan(pairs, signal) {
    const found = [];
    // 800 пар даже с 19-значными идентификаторами укладываются в 64 КБ запроса.
    const size = Math.min(state.limit_repeat_pairs, 800);
    for (let start = 0; start < pairs.length; start += size) {
        const result = await json(root.dataset.repeatUrl, {
            method: "POST", data: { pairs: pairs.slice(start, start + size) }, signal,
        });
        found.push(...result.warnings);
    }
    return found;
}

function forgetWarnings(pairs) {
    for (const { employee_id, item_id } of pairs) {
        const key = pairKey(employee_id, item_id);
        warnings.delete(key);
        checkedPairs.delete(key);
    }
}

function rememberWarnings(pairs, found) {
    forgetWarnings(pairs);
    for (const { employee_id, item_id } of pairs) checkedPairs.add(pairKey(employee_id, item_id));
    for (const warning of found) warnings.set(pairKey(warning.employee_id, warning.item_id), warning);
}

function showRepeatCount(pairs) {
    const count = pairs.filter(pair => warnings.has(pairKey(pair.employee_id, pair.item_id))).length;
    element("repeat-status").textContent = pairs.length ? "Проверено назначений: " + pairs.length + ". Повторов: " + count + "."
        : "Нет назначений для проверки.";
}

function cancelRepeatCheck() {
    repeatCheck?.controller.abort();
    repeatCheck = null;
    repeatQueued = false;
}

async function checkRepeats({ force = false } = {}) {
    if (!root.dataset.repeatUrl) return;
    const all = editable && (force || repeatsOnly());
    if (repeatCheck && !force) {
        if (repeatCheck.force || (repeatCheck.all && all)) return;
        if (!repeatCheck.all && !all) {
            repeatQueued = true;
            return;
        }
    }
    cancelRepeatCheck();
    const assignments = repeatPairs(all ? [...members.values()] : visibleMembers());
    if (force) {
        forgetWarnings(assignments);
        if (repeatsOnly()) renderRows();
        else updateWarnings();
    }
    const pairs = assignments.filter(pair => !checkedPairs.has(pairKey(pair.employee_id, pair.item_id)));
    if (!pairs.length) {
        showRepeatCount(assignments);
        return;
    }
    const controller = new AbortController();
    repeatCheck = { controller, all, force };
    const text = element("repeat-status");
    text.textContent = "Проверка повторов…";
    try {
        const found = await scan(pairs, controller.signal);
        if (controller.signal.aborted) return;
        rememberWarnings(pairs, found);
        if (repeatsOnly()) renderRows();
        else updateWarnings();
        if (currentEmployee && element("employee-detail").classList.contains("show")) renderEmployee(currentEmployee);
        showRepeatCount(assignments);
    } catch (error) {
        if (!controller.signal.aborted) text.textContent = "Проверка не выполнена. " + error.message;
    } finally {
        if (repeatCheck?.controller === controller) {
            repeatCheck = null;
            if (repeatQueued) {
                repeatQueued = false;
                void checkRepeats();
            }
        }
    }
}

function warningText(warning) {
    const [year, month, day] = warning.previous_request_date.split("-");
    return "Повтор выдачи. Заявка № " + warning.previous_request_id + " от " + day + "." + month + "." + year
        + ". Осталось " + warning.remaining_days + " дн. из " + warning.validity_days + ".";
}

function renderEmployee(member) {
    element("employee-title").textContent = member.full_name;
    element("employee-number").textContent = member.personnel_number || "—";
    element("employee-organization").textContent = member.snapshot_organization_name || "—";
    element("employee-position").textContent = member.position_name || "—";
    element("employee-department").textContent = member.department_name || "—";
    const list = element("employee-assignments");
    list.replaceChildren();
    if (!member.assignments.length) {
        const empty = element("employee-assignment-template").content.firstElementChild.cloneNode(true);
        empty.textContent = "СИЗ не назначены.";
        list.append(empty);
    }
    for (const assignment of member.assignments) {
        const item = "name" in assignment ? assignment : catalog.get(assignment.item_id);
        const row = element("employee-assignment-template").content.firstElementChild.cloneNode(true);
        row.querySelector("[data-item-name]").textContent = item.name;
        row.querySelector("[data-item-label]").textContent = item.category + " · " + item.validity_days + " дн.";
        const warning = warnings.get(pairKey(member.employee_id, assignment.item_id));
        if (warning) {
            const label = row.querySelector("[data-item-warning]");
            label.hidden = false;
            label.textContent = warningText(warning);
        }
        list.append(row);
    }
}

const offcanvas = element("employee-detail");
const offcanvasBackground = [
    document.querySelector(".vq-header"),
    document.getElementById("platform-navigation"),
    document.getElementById("main"),
].filter(Boolean);
const previousInertState = new Map(offcanvasBackground.map(target => [target, target.inert]));

function setOffcanvasBackgroundInert(inert) {
    for (const target of offcanvasBackground) {
        target.inert = inert ? true : previousInertState.get(target);
    }
}

offcanvas.addEventListener("show.bs.offcanvas", event => {
    currentEmployee = members.get(Number(event.relatedTarget?.closest("tr")?.dataset.memberId));
    if (!currentEmployee) {
        event.preventDefault();
        return;
    }
    renderEmployee(currentEmployee);
    const history = element("load-employee-history");
    if (history) {
        history.setAttribute("hx-get", history.dataset.historyUrl.replace("/0/history/", "/" + currentEmployee.employee_id + "/history/"));
        history.setAttribute("hx-target", "#employee-history");
        history.setAttribute("hx-indicator", "#employee-history-loading");
        element("employee-history").replaceChildren();
        const error = history.parentElement.querySelector("[data-fragment-error]");
        error.hidden = true;
        htmx.process(history);
    }
    void checkRepeats();
});

offcanvas.addEventListener("shown.bs.offcanvas", () => {
    setOffcanvasBackgroundInert(true);
});

offcanvas.addEventListener("keydown", event => {
    if (event.key !== "Tab" || event.defaultPrevented) return;

    // У изолированного фона нет следующей цели для штатного переноса фокуса Bootstrap.
    const controls = Array.from(offcanvas.querySelectorAll("button:enabled, a[href]"))
        .filter(control => control.tabIndex >= 0 && control.checkVisibility({visibilityProperty: true}));
    const first = controls[0];
    const last = controls.at(-1);
    if (event.target !== (event.shiftKey ? first : last)) return;
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
});

offcanvas.addEventListener("hide.bs.offcanvas", () => {
    setOffcanvasBackgroundInert(false);
    const history = element("load-employee-history");
    if (history) htmx.trigger(history, "htmx:abort");
    currentEmployee = null;
});

function withPage(change) {
    change();
    renderRows();
    void checkRepeats();
}

function draftChanged() {
    dirty = signature(recordPayload()) !== savedPayload;
    cancelRepeatCheck();
    renderRows();
    void checkRepeats();
}

if (editable) {
    const pageSelection = element("select-page");
    element("member-query").addEventListener("input", () => withPage(() => { memberPage = 1; }));
    element("member-filter").addEventListener("change", () => withPage(() => { memberPage = 1; }));
    element("member-previous").addEventListener("click", () => withPage(() => { memberPage--; }));
    element("member-next").addEventListener("click", () => withPage(() => { memberPage++; }));
    element("member-rows").addEventListener("change", event => {
        if (!event.target.matches("[data-select-member]")) return;
        const id = Number(event.target.closest("tr").dataset.memberId);
        if (event.target.checked) selected.add(id);
        else selected.delete(id);
        if (element("member-filter").value === "selected") renderRows();
        else renderSelection();
    });
    pageSelection.addEventListener("change", () => {
        for (const member of visibleMembers()) {
            if (pageSelection.checked) selected.add(member.employee_id);
            else selected.delete(member.employee_id);
        }
        if (element("member-filter").value === "selected") renderRows();
        else renderSelection();
    });
    element("select-filtered").addEventListener("click", () => {
        if (incompleteRepeatFilter()) return;
        for (const member of filteredMembers()) selected.add(member.employee_id);
        renderSelection();
    });
    element("clear-selection").addEventListener("click", () => {
        selected.clear();
        if (element("member-filter").value === "selected") renderRows();
        else renderSelection();
    });
    element("remove-people").addEventListener("click", () => {
        if (busy || stale) return;
        forgetWarnings(repeatPairs([...selected].map(id => members.get(id))));
        for (const id of selected) members.delete(id);
        selected.clear();
        draftChanged();
        bootstrap.Modal.getInstance(element("remove-modal")).hide();
        element("select-filtered").focus();
    });
    window.addEventListener("beforeunload", event => {
        if (!dirty && !busy) return;
        event.preventDefault();
        event.returnValue = "";
    });
}

const picker = element("employee-picker");
if (picker) connectPicker(picker, () => members, (people, origin) => {
    if (busy || stale) return false;
    if (members.size + people.length > state.limit_members) {
        report("В заявке допускается до " + state.limit_members + " сотрудников.", origin);
        return false;
    }
    for (const person of people) {
        members.set(person.employee_id, person);
        selected.add(person.employee_id);
    }
    element("member-query").value = "";
    element("member-filter").value = "selected";
    memberPage = 1;
    draftChanged();
    toast("Добавлено в черновик: " + people.length + ".");
    return true;
}, report);

element("check-repeats")?.addEventListener("click", () => { void checkRepeats({ force: true }); });
void checkRepeats();

const assignmentModal = element("assignment-modal");
if (assignmentModal) {
    const form = element("assignment-form");
    const operation = form.elements.operation;
    const apply = element("apply-assignment");
    const preview = element("assignment-preview");
    const summary = element("assignment-summary");
    let targetIds = [];
    let review = null;
    let pending = null;
    let restoreEmployee = null;

    function clearReview() {
        pending?.abort();
        pending = null;
        review = null;
        apply.disabled = true;
        preview.replaceChildren();
    }

    function updateOptions() {
        for (const input of form.querySelectorAll("[data-inactive]")) {
            input.disabled = operation.value === "add";
            if (input.disabled) input.checked = false;
        }
    }

    assignmentModal.addEventListener("show.bs.modal", event => {
        if (busy || stale) {
            event.preventDefault();
            return;
        }
        targetIds = restoreEmployee ? [restoreEmployee] : [...selected];
        form.reset();
        updateOptions();
        clearReview();
        report("", form);
        summary.textContent = "Сотрудников: " + targetIds.length + ".";
    });

    assignmentModal.addEventListener("hide.bs.modal", clearReview);
    assignmentModal.addEventListener("hidden.bs.modal", () => {
        if (restoreEmployee) {
            element("member-rows").querySelector('[data-member-id="' + restoreEmployee + '"] button')?.focus();
        }
        restoreEmployee = null;
    });

    element("employee-edit-assignments").addEventListener("click", () => {
        restoreEmployee = currentEmployee.employee_id;
        offcanvas.addEventListener("hidden.bs.offcanvas", () => {
            bootstrap.Modal.getOrCreateInstance(assignmentModal).show();
        }, { once: true });
        bootstrap.Offcanvas.getInstance(offcanvas).hide();
    });

    form.addEventListener("input", () => {
        clearReview();
        updateOptions();
        summary.textContent = "Сотрудников: " + targetIds.length + ".";
        report("", form);
    });

    form.addEventListener("submit", async event => {
        event.preventDefault();
        clearReview();
        report("", form);
        if (busy || stale) return;
        const items = new FormData(form).getAll("items").map(Number);
        if (!items.length) {
            report("Выберите позиции для изменения.", form);
            return;
        }
        const adding = operation.value === "add";
        const changes = [];
        for (const id of targetIds) {
            const member = members.get(id);
            const assigned = new Set(member.assignments.map(item => item.item_id));
            const affected = items.filter(item => adding !== assigned.has(item));
            if (adding && assigned.size + affected.length > state.limit_assignments) {
                report("Превышено число СИЗ у сотрудника " + member.full_name + ".", form);
                return;
            }
            for (const item of affected) changes.push({ employee_id: id, item_id: item });
        }
        if (!changes.length) {
            report("Выбранные позиции не изменятся.", form);
            return;
        }
        const controller = new AbortController();
        pending = controller;
        try {
            if (adding) summary.textContent = "Проверка повторов…";
            const found = adding ? await scan(changes, controller.signal) : [];
            if (controller.signal.aborted) return;
            review = { adding, changes, found };
            summary.textContent = (adding ? "Будет назначено: " : "Будет снято: ") + changes.length
                + ". Предупреждений о повторах: " + found.length + ".";
            const countByItem = new Map();
            for (const change of changes) countByItem.set(change.item_id, (countByItem.get(change.item_id) || 0) + 1);
            const summaryList = document.createElement("ul");
            for (const [id, count] of countByItem) {
                const line = element("assignment-warning-template").content.firstElementChild.cloneNode(true);
                line.textContent = catalog.get(id).name + " · сотрудников " + count;
                summaryList.append(line);
            }
            preview.append(summaryList);
            if (found.length) {
                const list = document.createElement("ul");
                for (const warning of found.slice(0, 20)) {
                    const line = element("assignment-warning-template").content.firstElementChild.cloneNode(true);
                    line.textContent = members.get(warning.employee_id).full_name + " · " + catalog.get(warning.item_id).name
                        + ". " + warningText(warning);
                    list.append(line);
                }
                preview.append(list);
            }
            apply.disabled = false;
        } catch (error) {
            if (!controller.signal.aborted) {
                summary.textContent = "";
                report("Не удалось проверить повторную выдачу. " + error.message, form);
            }
        } finally {
            if (pending === controller) pending = null;
        }
    });

    apply.addEventListener("click", () => {
        if (!review || busy || stale) return;
        const { adding, changes, found } = review;
        if (adding) rememberWarnings(changes, found);
        else forgetWarnings(changes);
        for (const { employee_id, item_id } of changes) {
            const member = members.get(employee_id);
            if (adding) member.assignments.push({ item_id });
            else member.assignments = member.assignments.filter(item => item.item_id !== item_id);
        }
        draftChanged();
        toast("Черновик изменён. Сохраните заявку.");
        bootstrap.Modal.getInstance(assignmentModal).hide();
    });
}

function reloadWithMessage(message) {
    history.replaceState({ ...history.state, workwearMessage: message }, "");
    location.reload();
}

if (history.state?.workwearMessage) {
    toast(history.state.workwearMessage);
    const { workwearMessage, ...otherState } = history.state;
    history.replaceState(otherState, "");
}

async function write(origin, url, method, data, onSuccess) {
    if (busy || stale) return;
    busy = true;
    report("", origin);
    renderSelection();
    const button = origin.matches("button") ? origin : origin.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
        const result = await json(url, { method, data: { ...data, expected_version: version } });
        await onSuccess(result);
    } catch (error) {
        if (error.code === "stale_version") stale = true;
        report(error.message + (stale && editable ? ". Локальные изменения остались в редакторе." : ""), origin);
    } finally {
        busy = false;
        button.disabled = stale;
        renderSelection();
    }
}

function save(origin, finish) {
    const payload = recordPayload();
    void write(origin, root.dataset.syncUrl, "POST", { members: payload, finish }, async result => {
        version = result.version;
        savedPayload = signature(payload);
        dirty = false;
        if (finish) {
            busy = false;
            reloadWithMessage("Заявка завершена. Исключено без позиций: " + result.completion.excluded_members + ".");
            return;
        }
        try {
            await refreshComposition();
            savedPayload = signature(recordPayload());
            renderRows();
            toast("Заявка сохранена.");
        } catch (error) {
            stale = true;
            const detail = error instanceof TypeError ? "Не удалось прочитать сохранённый состав." : error.message;
            report("Сохранение подтверждено. " + detail + " Обновите страницу заявки.", origin);
        }
    });
}

element("save-draft")?.addEventListener("click", event => save(event.currentTarget, false));
element("finish-modal")?.addEventListener("show.bs.modal", () => {
    const people = [...members.values()];
    const count = people.filter(member => !member.assignments.length).length;
    element("finish-summary").textContent = count === people.length
        ? "Добавьте хотя бы одно назначение для завершения заявки."
        : "Сотрудников без позиций будет исключено: " + count + ".";
    element("finish-confirmation").checked = false;
    element("finish-form").querySelector('button[type="submit"]').disabled = count === people.length || stale;
});
element("finish-form")?.addEventListener("submit", event => {
    event.preventDefault();
    save(event.currentTarget, true);
});
element("reopen-modal")?.addEventListener("shown.bs.modal", () => element("reopen-reason").focus());
for (const name of ["reopen", "delete"]) {
    element(name + "-modal")?.addEventListener("show.bs.modal", () => {
        element(name + "-confirmation").checked = false;
    });
}
element("reopen-form")?.addEventListener("submit", event => {
    event.preventDefault();
    const form = event.currentTarget;
    void write(form, root.dataset.reopenUrl, "POST", { reason: element("reopen-reason").value }, () => {
        reloadWithMessage("Заявка возвращена в работу.");
    });
});
element("delete-form")?.addEventListener("submit", event => {
    event.preventDefault();
    void write(event.currentTarget, root.dataset.requestApi, "DELETE", {}, () => {
        dirty = false;
        busy = false;
        location.assign(element("registry-back").href);
    });
});
