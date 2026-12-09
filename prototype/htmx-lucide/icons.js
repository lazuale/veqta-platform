/* Пути взяты из Lucide 1.89.0. Все значки имеют одну геометрию и толщину линий. */
const ICONS = Object.freeze({
    search: '<path d="m21 21-4.34-4.34"/><circle cx="11" cy="11" r="8"/>',
    plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
    "user-round": '<circle cx="12" cy="8" r="5"/><path d="M20 21a8 8 0 0 0-16 0"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "list-filter": '<path d="M2 5h20"/><path d="M6 12h12"/><path d="M9 19h6"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>'
});

export function iconSvg(name) {
    if (!Object.hasOwn(ICONS, name)) return "";
    return '<svg class="icon-svg" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none" aria-hidden="true" focusable="false">' + ICONS[name] + '</svg>';
}

export function decorateIcons(root = document) {
    if (!root.querySelectorAll) return;
    for (const element of root.querySelectorAll("[data-lucide]")) {
        const svg = iconSvg(element.dataset.lucide);
        if (svg) {
            element.innerHTML = svg;
            element.removeAttribute("data-lucide");
        }
    }
}
