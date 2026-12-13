export function connectPicker(modal, members, stage, report) {
    const directory = modal.querySelector("#directory-panel");
    const bulk = modal.querySelector("#bulk-panel");
    const form = bulk.querySelector("form");
    const presentInput = form.elements.present_employee_ids;
    const apply = modal.querySelector("#apply-people");
    const picked = new Map();
    let source = null;

    function candidate(input) {
        const { candidate: id, fullName, number, position, department, organization } = input.dataset;
        return {
            employee_id: Number(id), full_name: fullName, personnel_number: number,
            position_name: position, department_name: department, snapshot_organization_name: organization,
            assignments: [],
        };
    }

    function selection() {
        if (directory.classList.contains("active")) {
            return [...picked.values()].filter(person => !members().has(person.employee_id));
        }
        const unique = new Map();
        for (const input of bulk.querySelectorAll("[data-candidate]:checked:not(:disabled)")) {
            const person = candidate(input);
            if (!members().has(person.employee_id)) unique.set(person.employee_id, person);
        }
        return [...unique.values()];
    }

    function update() {
        for (const input of directory.querySelectorAll("[data-candidate]")) {
            const id = Number(input.dataset.candidate);
            input.disabled = members().has(id);
            input.checked = !input.disabled && picked.has(id);
            const status = input.closest("tr").querySelector("[data-picker-status]");
            status.textContent = input.disabled ? "Уже в заявке" : "В актуальной выгрузке";
        }
        const count = selection().length;
        apply.disabled = count === 0;
        modal.querySelector("#picker-selection").textContent = "Выбрано: " + count;
    }

    modal.addEventListener("show.bs.modal", () => {
        presentInput.value = JSON.stringify([...members().keys()]);
        update();
    });

    modal.addEventListener("shown.bs.tab", update);
    modal.addEventListener("htmx:before:request", event => { source = event.detail.ctx.sourceElement; });
    modal.addEventListener("htmx:after:swap", update);
    modal.addEventListener("change", event => {
        const input = event.target;
        if (input.matches("[data-candidate]") && directory.contains(input)) {
            const person = candidate(input);
            if (input.checked) picked.set(person.employee_id, person);
            else picked.delete(person.employee_id);
        }
        update();
    });

    modal.querySelector("#bulk-lines").addEventListener("input", () => {
        htmx.trigger(form, "htmx:abort");
        modal.querySelector("#bulk-results").replaceChildren();
        update();
    });

    modal.addEventListener("hide.bs.modal", () => {
        if (source) htmx.trigger(source, "htmx:abort");
        source = null;
    });
    modal.addEventListener("hidden.bs.modal", () => {
        picked.clear();
        form.reset();
        modal.querySelector("#bulk-results").replaceChildren();
        update();
        report("", modal);
    });

    apply.addEventListener("click", () => {
        if (stage(selection(), modal)) bootstrap.Modal.getInstance(modal).hide();
    });
}
