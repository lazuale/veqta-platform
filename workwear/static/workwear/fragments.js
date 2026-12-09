function scope(event) {
    return event.detail?.ctx?.target?.closest("[data-fragment-scope]");
}

function report(event, message) {
    const alert = scope(event)?.querySelector("[data-fragment-error]");
    if (alert) {
        alert.textContent = message;
        alert.hidden = !message;
    }
}

document.addEventListener("htmx:before:request", event => report(event, ""));

document.addEventListener("htmx:after:request", event => {
    const response = event.detail.ctx.response.raw;
    if (scope(event) && response.redirected) {
        event.preventDefault();
        location.assign(response.url);
    }
});

document.addEventListener("htmx:response:error", event => {
    const { status } = event.detail.ctx.response;
    if (status === 400 && event.detail.ctx.sourceElement?.hasAttribute("hx-status:400")) return;
    report(event, status === 403 ? "Недостаточно прав для просмотра данных." : "Не удалось получить данные. Повторите запрос.");
});

document.addEventListener("htmx:error", event => {
    report(event, "Не удалось получить данные. Проверьте соединение и повторите запрос.");
});

const focusOrigins = new WeakMap();

document.addEventListener("htmx:before:swap", event => {
    const { ctx } = event.detail;
    if (scope(event) && ctx.sourceElement === document.activeElement && ctx.sourceElement.matches("nav a")) {
        focusOrigins.set(ctx, { sourceId: ctx.sourceElement.id, targetId: ctx.target.id });
    }
});

document.addEventListener("htmx:after:swap", event => {
    const origin = focusOrigins.get(event.detail.ctx);
    if (!origin) return;
    const fragment = document.getElementById(origin.targetId);
    (document.getElementById(origin.sourceId) || fragment?.querySelector("nav a") || fragment)?.focus();
});
