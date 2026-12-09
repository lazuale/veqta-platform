function registryRequest(event) {
    const { ctx } = event.detail;
    return ctx?.target?.id === "registry-results" ? ctx : null;
}

function reportRegistryError(message) {
    const alert = document.getElementById("registry-error");
    if (alert) {
        alert.textContent = message;
        alert.hidden = !message;
    }
}

document.addEventListener("htmx:before:request", event => {
    if (registryRequest(event)) reportRegistryError("");
});

document.addEventListener("htmx:after:request", event => {
    const ctx = registryRequest(event);
    if (!ctx || !ctx.response.raw.redirected) return;
    event.preventDefault();
    location.assign(ctx.response.raw.url);
});

document.addEventListener("htmx:response:error", event => {
    const status = registryRequest(event)?.response.status;
    if (!status || status === 400) return;
    reportRegistryError(status === 403 ? "Недостаточно прав для просмотра заявок." : "Не удалось загрузить заявки. Повторите запрос.");
});

document.addEventListener("htmx:error", event => {
    if (registryRequest(event) && event.detail.ctx.request.signal?.aborted !== true) {
        reportRegistryError("Не удалось загрузить заявки. Проверьте соединение и повторите запрос.");
    }
});
