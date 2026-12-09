import { decorateIcons } from "/portal/static/portal/icons.js";

const STATUS_BADGES = Object.freeze({
    "В работе": "primary",
    "Ожидание": "warning",
    "Завершена": "success",
    "Свободна": "secondary",
});

function setText(id, value) {
    const element = document.getElementById(id);
    if (element) element.textContent = value || "—";
}

function initialize() {
    decorateIcons();

    const taskModal = document.getElementById("taskModal");
    const taskForm = document.getElementById("taskForm");
    const taskToast = document.getElementById("taskToast");
    const taskDetails = document.getElementById("taskDetails");
    const taskActionModal = document.getElementById("taskActionModal");

    taskDetails?.addEventListener("show.bs.offcanvas", event => {
        const trigger = event.relatedTarget;
        if (!trigger) return;
        const data = trigger.dataset;
        setText("detailNumber", "Задача № " + data.taskId);
        setText("taskDetailsTitle", data.taskTitle);
        setText("detailSource", data.taskSource);
        setText("detailAssignee", data.taskAssignee);
        setText("detailDue", data.taskDue);
        const status = document.getElementById("detailStatus");
        if (status) {
            status.textContent = data.taskStatus || "—";
            status.className = "badge text-bg-" + (STATUS_BADGES[data.taskStatus] || "secondary");
        }
    });

    taskActionModal?.addEventListener("show.bs.modal", event => {
        const trigger = event.relatedTarget;
        if (!trigger) return;
        setText("taskActionTitle", "Действие по задаче № " + trigger.dataset.taskId);
        setText("actionTaskTitle", trigger.dataset.taskTitle);
    });

    document.body.addEventListener("task-created", () => {
        if (taskModal && window.bootstrap)
            window.bootstrap.Modal.getOrCreateInstance(taskModal).hide();
        taskForm?.reset();
        taskForm?.classList.remove("was-validated");
        setText("formError", "");
        setText("toastMessage", "Задача создана.");
        if (taskToast && window.bootstrap)
            window.bootstrap.Toast.getOrCreateInstance(taskToast).show();
    });

    document.body.addEventListener("htmx:after:swap", event => {
        const target = event.detail?.ctx?.target;
        if (target) decorateIcons(target);
    });

    taskModal?.addEventListener("hidden.bs.modal", () => {
        taskForm?.reset();
        taskForm?.classList.remove("was-validated");
        setText("formError", "");
    });
}

if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", initialize, { once: true });
else
    initialize();
