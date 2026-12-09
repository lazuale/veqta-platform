/* Выбранные контуры Lucide 1.89.0. Runtime-каталог иконок не загружается. */
const ICONS = Object.freeze({
  search: '<path d="m21 21-4.34-4.34"/><circle cx="11" cy="11" r="8"/>',
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  back: '<path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>',
  chev: '<path d="m9 18 6-6-6-6"/>',
  "chevron-right": '<path d="m9 18 6-6-6-6"/>',
  "chevron-down": '<path d="m6 9 6 6 6-6"/>',
  clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
  alert: '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
  x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  people: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
  shirt: '<path d="M20.38 3.46 16 2a4 4 0 0 1-8 0L3.62 3.46a2 2 0 0 0-1.28 1.87V8l3 2 2-2v13h9V8l2 2 3-2V5.33a2 2 0 0 0-1.34-1.87Z"/>',
  "user-round": '<circle cx="12" cy="8" r="5"/><path d="M20 21a8 8 0 0 0-16 0"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  "log-out": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>',
  "list-filter": '<path d="M2 5h20"/><path d="M6 12h12"/><path d="M9 19h6"/>'
});

export function iconSvg(name) {
  if (!Object.hasOwn(ICONS, name)) return "";
  return '<svg xmlns="http://www.w3.org/2000/svg" class="vq-icon icon-svg" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' + ICONS[name] + '</svg>';
}

export function installIconTokens(root = document) {
  const element = root.documentElement;
  if (!element) return;
  const image = svg => 'url("data:image/svg+xml,' + encodeURIComponent(svg) + '")';
  for (const name of ["chevron-down", "check", "alert"]) {
    element.style.setProperty("--vq-icon-" + name, image(iconSvg(name)));
  }
  const color = root.defaultView?.getComputedStyle(element)
    .getPropertyValue("--vq-text-muted").trim() || "#626f7f";
  element.style.setProperty(
    "--vq-select-chevron",
    image(iconSvg("chevron-down").replace('stroke="currentColor"', 'stroke="' + color + '"'))
  );
}

export function decorateIcons(root = document) {
  if (!root.querySelectorAll) return;
  for (const element of root.querySelectorAll("[data-vq-icon], [data-lucide]")) {
    const name = element.dataset.vqIcon || element.dataset.lucide;
    const svg = iconSvg(name);
    if (svg) {
      element.innerHTML = svg;
      element.removeAttribute("data-lucide");
    }
  }
}
