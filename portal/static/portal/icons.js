/* Выбранные контуры Lucide 1.91.0. Runtime-каталог иконок не загружается. */
const ICONS = {
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  back: '<path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>',
  'chevron-right': '<path d="m9 18 6-6-6-6"/>',
  'chevron-down': '<path d="m6 9 6 6 6-6"/>',
  'list-checks': '<path d="M13 5h8"/><path d="M13 12h8"/><path d="M13 19h8"/><path d="m3 17 2 2 4-4"/><path d="m3 7 2 2 4-4"/>',
  shirt: '<path d="M20.38 3.46 16 2a4 4 0 0 1-8 0L3.62 3.46a2 2 0 0 0-1.34 2.23l.58 3.47a1 1 0 0 0 .99.84H6v10c0 1.1.9 2 2 2h8a2 2 0 0 0 2-2V10h2.15a1 1 0 0 0 .99-.84l.58-3.47a2 2 0 0 0-1.34-2.23"/>',
};

export function iconSvg(name) {
  if (!Object.hasOwn(ICONS, name)) return "";
  return '<svg xmlns="http://www.w3.org/2000/svg" class="vq-icon icon-svg" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' + ICONS[name] + '</svg>';
}

export function installIconTokens(root = document) {
  const element = root.documentElement;
  if (!element) return;
  const image = svg => 'url("data:image/svg+xml,' + encodeURIComponent(svg) + '")';
  const chevron = iconSvg("chevron-down");
  const color = root.defaultView?.getComputedStyle(element).getPropertyValue("--bs-secondary").trim() || "#626f7f";
  element.style.setProperty("--vq-icon-chevron-down", image(chevron));
  element.style.setProperty(
    "--vq-select-chevron",
    image(chevron.replace('stroke="currentColor"', 'stroke="' + color + '"'))
  );
  element.dataset.vqIcons = "";
}

export function decorateIcons(root = document) {
  if (!root.querySelectorAll) return;
  for (const element of root.querySelectorAll("[data-vq-icon]")) {
    const name = element.dataset.vqIcon;
    const svg = iconSvg(name);
    if (svg) {
      element.innerHTML = svg;
    }
  }
}
