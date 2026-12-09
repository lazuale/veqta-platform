import { decorateIcons } from "/portal/static/portal/icons.js";

function initialize() {
    decorateIcons();

    document.addEventListener("click", event => {
        const open = event.target.closest("[data-dialog-open]");
        if (open) {
            document.querySelector(open.dataset.dialogOpen)?.showModal();
            return;
        }

        if (event.target.closest("[data-dialog-close]"))
            event.target.closest("dialog")?.close();
    });

    document.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        const menu = document.querySelector("details[open]");
        if (menu) {
            menu.open = false;
            menu.querySelector("summary")?.focus();
        }
    });

    document.body.addEventListener("task-created", () => {
        const dialog = document.getElementById("taskDialog");
        const form = document.getElementById("taskForm");
        if (dialog?.open) dialog.close();
        form?.reset();
        const feedback = document.getElementById("feedback");
        if (feedback) feedback.textContent = "Задача создана.";
    });

    document.body.addEventListener("htmx:after:swap", event => {
        const target = event.detail?.ctx?.target;
        if (target) decorateIcons(target);
    });
}

if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", initialize, { once: true });
else
    initialize();
